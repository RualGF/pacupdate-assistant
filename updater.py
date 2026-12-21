import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import replace
from functools import partial

import discovery
import flatpak
import gitlab
from aur import check_aur_updates
from cache import (
    ReleaseNotesCache,
    load_github_repo_cache,
    remember_pending_updates,
    save_github_repo_cache,
)
from config import (
    load_github_token,
    load_group_names,
    load_packages_map,
    load_release_notes_settings,
)
from github import (
    discover_github_repo,
    fetch_cachyos_kernel_notes,
    fetch_release_notes,
    is_trustworthy,
)
from models import ChangeType, PackageUpdate, VersionBump, dated_git_revision
from pacman import (
    PackageInfo,
    PythonDistribution,
    _split_version,
    get_foreign_package_versions,
    get_foreign_packages,
    get_python_distributions,
    package_update,
    parse_checkupdates,
    run_checkupdates,
)
from release_notes import (
    COMPONENT_PAGES,
    NotesLookupError,
    indexed_notes,
    notes_diagnostic,
)

MOZILLA_URLS = {
    "firefox": "https://www.firefox.com/en-US/firefox/{version}/releasenotes/",
    "thunderbird": "https://www.thunderbird.net/en-US/thunderbird/{version}/releasenotes/",
}
MIN_GROUP_SIZE = 5  # umbral para considerar que es un release real, no casualidad
PENDING_DETAILS_LIMIT = 3
REPOSITORY_SOURCE_PREFIXES = ("github:", "gitlab:", "gitlab-self:")


def get_updates() -> list[PackageUpdate]:
    return parse_checkupdates(run_checkupdates())


def _pending_versions(
    update: PackageUpdate, previous: str | None = None
) -> tuple[str, str]:
    """Compara con la última oferta o con la versión instalada si es nuevo."""
    if update.flatpak_ref:
        return (
            previous if previous is not None else update.old_pkgver
        ), update.new_pkgver
    old = previous if previous is not None else update.old_version
    old_ver, old_rel = _split_version(old)
    if old_ver and old_ver != update.new_pkgver and old_rel == update.new_pkgrel:
        return old_ver, update.new_pkgver
    return old, update.new_version


def _pending_counts(added: int, changed: int, unchanged: int) -> str:
    parts = []
    if added:
        parts.append("+1 nueva" if added == 1 else f"+{added} nuevas")
    if changed:
        parts.append("1 modificada" if changed == 1 else f"{changed} modificadas")
    if unchanged:
        parts.append(f"{unchanged} sin cambios")

    return "Desde la última consulta: " + " · ".join(parts)


def summarize_pending_changes(updates: list[PackageUpdate]) -> str:
    def pending_name(update: PackageUpdate) -> str:
        if update.flatpak_ref:
            return (
                f"{update.flatpak_kind}/{update.flatpak_ref} "
                f"(Flatpak · {update.flatpak_installation}/{update.flatpak_origin})"
            )
        return update.name

    by_name = {pending_name(update): update for update in updates}
    current = {
        name: update.new_pkgver if update.flatpak_ref else update.new_version
        for name, update in by_name.items()
    }
    previous, saved = remember_pending_updates(current)
    if not saved:
        return "No se pudo guardar la consulta para comparar los pendientes."
    if previous is None:
        return "Consulta guardada como referencia para la próxima comparación."

    added = sorted(current.keys() - previous.keys())
    changed = sorted(
        name
        for name in current.keys() & previous.keys()
        if current[name] != previous[name]
    )
    if not added and not changed:
        return ""

    unchanged = len(current) - len(added) - len(changed)
    lines = [_pending_counts(len(added), len(changed), unchanged)]
    if len(changed) <= PENDING_DETAILS_LIMIT:
        for name in changed:
            old, new = _pending_versions(by_name[name], previous[name])
            lines.append(f"   ↳ {name} {old or 'desconocida'} → {new or 'desconocida'}")
    if len(added) + len(changed) <= PENDING_DETAILS_LIMIT:
        for name in added:
            old, new = _pending_versions(by_name[name])
            detail = f"{old} → {new}" if old and new and old != new else new
            lines.append(f"   + {name} ({detail})" if detail else f"   + {name}")
    return "\n".join(lines)


def discover_source(
    u: PackageUpdate,
    info: PackageInfo,
    dist: PythonDistribution | None,
    foreign: bool,
    token: str | None,
) -> dict:
    if result := discovery.declared_source(info, dist, token):
        return result
    if dist and (result := discovery.pypi_source(dist, u.new_pkgver, token)):
        return result
    repo = discover_github_repo(
        pkgname=u.name,
        pkgbase=info.base or u.name,
        is_foreign=foreign,
        installed_from=info.installed_from,
    )
    if repo:
        return discovery.check_build_source(
            repo, info.base or u.name, u.old_version, token
        )
    return {"repo": None, "confidence": "low", "origin": "PKGBUILD"}


def resolve_github_repos(
    updates: list[PackageUpdate],
    pkg_info: dict[str, PackageInfo],
    sources: dict[str, str],
    *,
    foreign: set[str] | None = None,
) -> dict[str, str]:
    candidates = [
        u
        for u in updates
        if not u.flatpak_ref
        and u.change_type is ChangeType.VERSION
        and u.version_bump is not VersionBump.SNAPSHOT
        and not sources.get(u.name)
        and not u.notes_group
        and not u.family
    ]
    if not candidates:
        return {}

    cache = load_github_repo_cache()
    if foreign is None:
        foreign = get_foreign_packages()
    token = load_github_token()
    distributions = get_python_distributions(
        [u.name for u in candidates if u.name.startswith("python-")]
    )
    errors = {}
    changed = False
    for u in candidates:
        previous = cache.get(u.name, {})
        info = pkg_info.get(u.name, PackageInfo())
        dist = distributions.get(u.name)
        identity = discovery.identity(info, dist)
        if previous.get("identity") == identity and discovery.fresh(
            previous, u.new_pkgver
        ):
            continue
        try:
            result = discover_source(u, info, dist, u.name in foreign, token)
        except NotesLookupError as error:
            errors[u.name] = str(error)
            continue
        cache[u.name] = {
            **result,
            "version": u.new_pkgver,
            "identity": identity,
            "lookup_completed": True,
            "checked_at": time.time(),
        }
        changed = True
    if changed:
        save_github_repo_cache(cache)
    return errors


def detect_group_releases(
    updates: list[PackageUpdate],
    groups: dict[str, str],
    bases: dict[str, str] | None = None,
    sources: dict[str, str] | None = None,
    *,
    pkg_info: dict[str, PackageInfo] | None = None,
) -> tuple[list[dict], set[str]]:
    bases = bases or {}
    sources = sources or {}
    version_updates = [
        u for u in updates if not u.flatpak_ref and u.change_type is ChangeType.VERSION
    ]
    by_base, inherited_groups = _index_package_bases(
        version_updates, groups, bases, sources
    )
    _merge_multilib(by_base, sources, pkg_info or {})
    by_group, plasma_desktop = _index_package_groups(
        version_updates, groups, bases, sources, inherited_groups
    )
    releases, absorbed = [], set()
    for (group, old, new), packages in by_group.items():
        if len(packages) >= MIN_GROUP_SIZE:
            highlighted = (
                plasma_desktop.get((old, new), []) if group == "plasma" else []
            )
            members = [*packages, *highlighted]
            release = {
                "group": group,
                "old": old,
                "new": new,
                "count": len(members),
                "bump": members[0].version_bump,
                "highlighted": [u.name for u in highlighted],
                "components": [u.name for u in members],
            }
            releases.append(release)
            absorbed.update(member.name for member in members)

    for (base, old, new, _), packages in by_base.items():
        members = [member for member in packages if member.name not in absorbed]
        if len(members) >= 2:
            representative = next(
                (member for member in members if member.name == base), None
            )
            if representative is None:
                representative = next(
                    (member for member in members if member.name in sources), members[0]
                )
            releases.append(
                {
                    "group": base,
                    "old": old,
                    "new": new,
                    "count": len(members),
                    "bump": representative.version_bump,
                    "representative": representative,
                    "members": [member.name for member in members],
                }
            )
            absorbed.update(member.name for member in members)

    return releases, absorbed


def _index_package_bases(version_updates, groups, bases, sources):
    by_base = defaultdict(list)
    inherited_groups = defaultdict(set)
    categories = load_packages_map()
    for u in version_updates:
        base = bases.get(u.name, u.name)
        if base:
            if u.known and categories.get(base, u.category) != u.category:
                continue
            key = (base, u.old_pkgver, u.new_pkgver)
            if group := groups.get(u.name) or groups.get(base):
                inherited_groups[key].add(group)
            base_source = sources.get(base, "")
            if sources.get(u.name, "") in {"", base_source}:
                package_releases = (
                    (u.old_pkgrel, u.new_pkgrel)
                    if base_source.startswith("cachyos-kernel:")
                    else ()
                )
                by_base[base, u.old_pkgver, u.new_pkgver, package_releases].append(u)

    return by_base, inherited_groups


def _same_project(name, native, sources, pkg_info):
    source = sources.get(name, "")
    if source.startswith("shared:"):
        return shared_notes_parent(source) == native
    if source != sources.get(native, ""):
        return False
    if source.startswith(REPOSITORY_SOURCE_PREFIXES):
        return True
    if name not in pkg_info or native not in pkg_info:
        return False
    url = pkg_info[name].url.rstrip("/")
    native_url = pkg_info[native].url.rstrip("/")
    return url.startswith(("https://", "http://")) and url == native_url


def _merge_multilib(by_base, sources, pkg_info):
    """Solo combina bases presentes en el mismo salto de versión."""
    for key in list(by_base):
        base, old, new, revisions = key
        if not base.startswith("lib32-"):
            continue
        native = base.removeprefix("lib32-")
        target = (native, old, new, revisions)
        if target not in by_base or not _same_project(base, native, sources, pkg_info):
            continue
        native_names = {u.name for u in by_base[target]}
        if not any(u.name.removeprefix("lib32-") in native_names for u in by_base[key]):
            continue
        members = by_base[target] + by_base[key]
        if len({u.category for u in members}) == 1:
            by_base[target].extend(by_base.pop(key))


def _index_package_groups(version_updates, groups, bases, sources, inherited_groups):
    by_group = defaultdict(list)
    plasma_desktop = defaultdict(list)
    for u in version_updates:
        base = bases.get(u.name)
        group = groups.get(u.name) or groups.get(base)
        if not group:
            inherited = inherited_groups.get((base, u.old_pkgver, u.new_pkgver), set())
            group = next(iter(inherited)) if len(inherited) == 1 else None
        source = sources.get(u.name, "")
        u.notes_group = ""
        if group in COMPONENT_PAGES and (not source or source.startswith("link:")):
            u.notes_group = group
        if u.known:
            if u.category == "desktop" and group == "plasma" and not source:
                plasma_desktop[u.old_pkgver, u.new_pkgver].append(u)
        elif group:
            by_group[group, u.old_pkgver, u.new_pkgver].append(u)

    return by_group, plasma_desktop


def detect_group_rebuilds(
    updates: list[PackageUpdate],
    groups: dict[str, str],
    bases: dict[str, str],
) -> list[tuple[str, list[PackageUpdate]]]:
    by_base = defaultdict(list)
    by_group = defaultdict(list)
    for update in updates:
        if (
            update.flatpak_ref
            or update.known
            or update.change_type is not ChangeType.REBUILD
        ):
            continue
        base = bases.get(update.name, "")
        versions = (update.new_pkgver, update.old_pkgrel, update.new_pkgrel)
        if base:
            by_base[base, *versions].append(update)
        group = groups.get(update.name) or groups.get(base)
        if group:
            by_group[group, *versions].append(update)

    # Una base común es más específica que un grupo de pacman.
    result = []
    grouped = set()
    for index in (by_base, by_group):
        for (name, *_), candidates in index.items():
            members = [u for u in candidates if u.name not in grouped]
            if len(members) >= MIN_GROUP_SIZE:
                result.append((name, members))
                grouped.update(u.name for u in members)
    return result


def get_aur_updates() -> list[PackageUpdate]:
    installed = get_foreign_package_versions()
    raw_updates = check_aur_updates(set(installed), installed)

    return [
        package_update(item["name"], item["old"], item["new"]) for item in raw_updates
    ]


def resolve_one_changelog(
    u: PackageUpdate,
    sources: dict,
    cache: dict,
    token: str | None,
    *,
    discovery_errors: dict[str, str] | None = None,
    notes_cache: ReleaseNotesCache | None = None,
) -> dict | None:
    try:
        return _resolve_one_changelog(
            u, sources, cache, token, discovery_errors or {}, notes_cache
        )
    except NotesLookupError as error:
        return error.as_result()


def _resolve_one_changelog(
    u: PackageUpdate,
    sources: dict,
    cache: dict,
    token: str | None,
    discovery_errors: dict[str, str],
    notes_cache: ReleaseNotesCache | None,
) -> dict | None:
    raw_source = sources.get(u.name, "")
    if u.flatpak_ref:
        return _flatpak_notes(u, raw_source, notes_cache)

    if raw_source.startswith("flatpak:"):
        return None
    if raw_source.startswith("cachyos-kernel:"):
        base = raw_source.removeprefix("cachyos-kernel:")
        old_version = u.old_version.split(":")[-1]
        new_version = u.new_version.split(":")[-1]
        key = ("cachyos-kernel", "changes-since-v1", base, old_version, new_version)
        return _cached_notes(
            notes_cache,
            key,
            partial(fetch_cachyos_kernel_notes, base, old_version, new_version, token),
        )
    if u.change_type is not ChangeType.VERSION and not raw_source.startswith("link:"):
        return None

    if parent := shared_notes_parent(raw_source):
        if shared_notes_parent(sources.get(parent, "")):
            return None
        return _resolve_one_changelog(
            replace(u, name=parent),
            sources,
            cache,
            token,
            discovery_errors,
            notes_cache,
        )

    if direct := _direct_notes(u, raw_source, notes_cache):
        return direct
    if not raw_source:
        return _automatic_notes(
            u, cache.get(u.name, {}), discovery_errors.get(u.name), token, notes_cache
        )
    if not raw_source.startswith(REPOSITORY_SOURCE_PREFIXES):
        return notes_diagnostic("unknown_source", "Fuente configurada sin soporte.")

    return _project_notes(u, raw_source, token, notes_cache)


def _project_notes(u, source, token, notes_cache):
    settings = load_release_notes_settings(u.name)
    return _repository_notes(
        u,
        source,
        token,
        settings.get("file"),
        notes_cache,
        prefer_file=settings.get("prefer") == "file",
    )


def _direct_notes(
    u: PackageUpdate, raw_source: str, notes_cache: ReleaseNotesCache | None
) -> dict | None:
    if revision := dated_git_revision(u.new_pkgver):
        repo = (
            raw_source.removeprefix("github:")
            if raw_source.startswith("github:")
            else ""
        )
        url = f"https://github.com/{repo}/commit/{revision}" if repo else ""
        return {"type": "snapshot", "url": url}

    if raw_source.startswith("changelog:"):
        version = u.new_pkgver.split(":")[-1]
        index = raw_source.removeprefix("changelog:").format(
            version_series=".".join(version.split(".")[:2])
        )
        settings = load_release_notes_settings(u.name)
        return _cached_notes(
            notes_cache,
            ("changelog", index, version, settings),
            partial(indexed_notes, index, version, settings),
        )
    if raw_source.startswith("link:"):
        return {"type": "source", "url": raw_source.split(":", 1)[1]}
    if raw_source == "mozilla" and u.name in MOZILLA_URLS:
        return {
            "type": "link",
            "url": MOZILLA_URLS[u.name].format(version=u.new_pkgver),
        }
    if raw_source.startswith("template:"):
        ver = u.new_pkgver.split(":")[-1]
        parts = ver.split(".")
        url = raw_source.split(":", 1)[1].format(
            version=ver,
            version_dash="-".join(parts),
            version_series=".".join(parts[:2]),
            version_major=parts[0],
            version_compact="".join(parts),
        )
        return {"type": "link", "url": url}
    return None


def _flatpak_notes(
    u: PackageUpdate, raw_source: str, notes_cache: ReleaseNotesCache | None
) -> dict | None:
    if u.change_type is not ChangeType.VERSION:
        return None
    app_id = u.flatpak_ref.split("/", 1)[0]
    settings = (
        load_release_notes_settings(u.name) if raw_source == f"flatpak:{app_id}" else {}
    )
    ref = f"{u.flatpak_kind}/{u.flatpak_ref}"
    key = (
        "flatpak",
        ref,
        u.flatpak_origin,
        u.flatpak_installation,
        settings,
        u.new_pkgver,
    )
    notes = _cached_notes(
        notes_cache, key, partial(flatpak.fetch_release_notes, u, settings)
    )
    return notes or notes_diagnostic(
        "version_missing",
        "Sin notas para esta versión en AppStream o en la fuente configurada.",
    )


def _automatic_notes(
    u: PackageUpdate,
    entry: dict,
    error: str | None,
    token: str | None,
    notes_cache: ReleaseNotesCache | None,
) -> dict | None:
    if error or not discovery.fresh(entry, u.new_pkgver):
        entry = _python_alternative(u, token) or {}
        if error and not entry:
            return notes_diagnostic("unavailable", error)
    if issue := entry.get("issue"):
        return notes_diagnostic("unverified_source", issue)
    url = entry.get("release_url")
    if not entry.get("repo") or not is_trustworthy(entry.get("confidence", "")):
        if url:
            return _pypi_reference(url)
        return notes_diagnostic("unknown_source", "Fuente oficial sin identificar.")

    source = f"{entry.get('host', 'github')}:{entry['repo']}"
    notes = _project_notes(u, source, token, notes_cache)
    return _pypi_notes(notes, url) if url else notes


def _python_alternative(u: PackageUpdate, token: str | None) -> dict | None:
    """Si falta la asociación, nunca deducir el proyecto quitando python-."""
    if not (u.known and u.category == "development" and u.name.startswith("python-")):
        return None
    dist = get_python_distributions([u.name]).get(u.name)
    if dist and not dist.source:
        return discovery.pypi_source(dist, u.new_pkgver, token)
    return None


def _pypi_notes(notes: dict | None, url: str) -> dict:
    missing = _pypi_reference(url)
    if notes and (
        notes["type"] in {"text", "link"}
        or (notes["type"] == "range" and notes["target_found"])
    ):
        return notes
    if notes and notes["type"] == "range":
        return {**notes, "fallback": _pypi_fallback(notes["fallback"], missing)}
    return _pypi_fallback(notes, missing)


def _pypi_reference(url: str) -> dict:
    missing = notes_diagnostic(
        "version_missing",
        "Versión publicada en PyPI. Sin notas verificadas para esta versión.",
    )
    missing["url"] = url
    return missing


def _pypi_fallback(notes: dict | None, missing: dict) -> dict:
    if notes and notes.get("reason") == "unavailable":
        return {**notes, "url": missing["url"]}
    return missing


def _repository_notes(
    u: PackageUpdate,
    raw_source: str,
    token: str | None,
    notes_file: str | None,
    notes_cache: ReleaseNotesCache | None,
    *,
    prefer_file: bool = False,
) -> dict | None:
    if notes_file:
        major = u.new_pkgver.split(":")[-1].split(".", 1)[0]
        notes_file = notes_file.replace("{version_major}", major)
    if raw_source.startswith("github:"):
        repo = raw_source.split(":", 1)[1]
        fetch = partial(
            fetch_release_notes,
            repo,
            u.new_pkgver,
            token,
            notes_file,
            old_version=u.old_pkgver,
        )
        identity = ("github", repo.casefold())
        if prefer_file:
            fetch = partial(fetch, prefer_file=True)
            identity += ("prefer-file",)
    else:
        kind, project = raw_source.split(":", 1)
        host = "gitlab.com"
        if kind == "gitlab-self":
            host, project = project.split(":", 1)
        fetch = partial(
            gitlab.fetch_release_notes,
            project,
            u.new_pkgver,
            host=host,
            notes_file=notes_file,
            old_version=u.old_pkgver,
        )
        identity = ("gitlab", host.casefold(), project)
    return _cached_notes(
        notes_cache, (*identity, notes_file, u.old_pkgver, u.new_pkgver), fetch
    )


def _cached_notes(
    notes_cache: ReleaseNotesCache | None, key: tuple, fetch: Callable[[], dict | None]
) -> dict | None:
    return notes_cache.get_or_fetch(key, fetch) if notes_cache is not None else fetch()


def shared_notes_parent(source: str) -> str:
    return source.removeprefix("shared:") if source.startswith("shared:") else ""


def classify_updates(
    updates: list[PackageUpdate],
    seen: set[str],
    *,
    bases: dict[str, str] | None = None,
    groups: dict[str, str] | None = None,
) -> None:
    packages_map = load_packages_map()
    families = load_group_names()
    bases = bases or {}
    groups = groups or {}
    for u in updates:
        u.is_new = u.name not in seen
        u.known = u.name in packages_map and u.name not in families
        u.family = ""
        if u.known:
            u.category = packages_map[u.name]
            continue
        if u.flatpak_ref:
            u.category = (
                "flatpak-runtimes" if u.flatpak_kind == "runtime" else "applications"
            )
            continue

        base = bases.get(u.name, u.name)
        group = groups.get(u.name) or groups.get(base)
        if base in packages_map:
            u.family = base
        elif group in families:
            u.family = group
        u.category = packages_map.get(u.family, "system")
