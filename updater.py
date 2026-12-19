from collections import defaultdict
from collections.abc import Callable
from dataclasses import replace
from functools import partial

import flatpak
import gitlab
import pypi
from aur import check_aur_updates
from cache import (
    ReleaseNotesCache,
    load_github_repo_cache,
    remember_pending_updates,
    save_github_repo_cache,
)
from config import load_github_token, load_packages_map, load_release_notes_settings
from github import (
    discover_github_repo,
    fetch_cachyos_kernel_notes,
    fetch_release_notes,
    is_trustworthy,
    verify_repo,
)
from models import ChangeType, PackageUpdate, VersionBump, dated_git_revision
from pacman import (
    PackageInfo,
    _split_version,
    get_foreign_package_versions,
    get_foreign_packages,
    package_update,
    parse_checkupdates,
    run_checkupdates,
)
from release_notes import NotesLookupError, notes_diagnostic

MOZILLA_URLS = {
    "firefox": "https://www.firefox.com/en-US/firefox/{version}/releasenotes/",
    "thunderbird": "https://www.thunderbird.net/en-US/thunderbird/{version}/releasenotes/",
}
MIN_GROUP_SIZE = 5  # umbral para considerar que es un release real, no casualidad
PENDING_DETAILS_LIMIT = 3
REPOSITORY_SOURCE_PREFIXES = ("github:", "gitlab:", "gitlab-self:")
EXPLICIT_SOURCE_PREFIXES = (
    *REPOSITORY_SOURCE_PREFIXES,
    "link:",
    "template:",
    "flatpak:",
    "shared:",
    "cachyos-kernel:",
)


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


def resolve_github_repos(
    updates: list[PackageUpdate],
    pkg_info: dict[str, PackageInfo],
    sources: dict[str, str],
    *,
    foreign: set[str] | None = None,
) -> dict[str, str]:
    candidates = []
    for update in updates:
        source = sources.get(update.name, "")
        if (
            not update.flatpak_ref
            and update.change_type is ChangeType.VERSION
            and update.version_bump is not VersionBump.SNAPSHOT
            and source != "mozilla"
            and not source.startswith(EXPLICIT_SOURCE_PREFIXES)
        ):
            candidates.append(update)
    if not candidates:
        return {}

    cache = load_github_repo_cache()
    if foreign is None:
        foreign = get_foreign_packages()
    token = load_github_token()
    errors = {}
    changed = False

    for u in candidates:
        previous = cache.get(u.name, {})
        if previous.get("repo") or (
            previous.get("lookup_completed") and previous.get("version") == u.new_pkgver
        ):
            continue
        info = pkg_info.get(u.name)
        try:
            repo = discover_github_repo(
                pkgname=u.name,
                pkgbase=info.base if info and info.base else u.name,
                is_foreign=u.name in foreign,
                installed_from=info.installed_from if info else "",
            )
            if repo:
                verification = verify_repo(repo, u.name, u.old_version, token)
                cache[u.name] = {"repo": repo, "confidence": verification["confidence"]}
            else:
                cache[u.name] = {
                    "repo": None,
                    "confidence": "low",
                    "version": u.new_pkgver,
                    "lookup_completed": True,
                }
            changed = True
        except NotesLookupError as error:
            errors[u.name] = str(error)

    if changed:
        save_github_repo_cache(cache)
    return errors


def detect_group_releases(
    updates: list[PackageUpdate],
    groups: dict[str, str],
    bases: dict[str, str] | None = None,
    sources: dict[str, str] | None = None,
) -> tuple[list[dict], set[str]]:
    bases = bases or {}
    sources = sources or {}
    version_updates = [
        u for u in updates if not u.flatpak_ref and u.change_type is ChangeType.VERSION
    ]
    by_base, inherited_groups = _index_package_bases(
        version_updates, groups, bases, sources
    )
    by_group, plasma_desktop, gear_notes_members = _index_package_groups(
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
            }
            if group == "kde-applications":
                release["notes_members"] = gear_notes_members.get((old, new), [])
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
    for u in version_updates:
        base = bases.get(u.name)
        if base:
            key = (base, u.old_pkgver, u.new_pkgver)
            if group := groups.get(u.name):
                inherited_groups[key].add(group)
            base_source = sources.get(base, "")
            if sources.get(u.name, "") in {"", base_source}:
                notes_base = shared_notes_parent(base_source)
                package_releases = (
                    (u.old_pkgrel, u.new_pkgrel)
                    if base_source.startswith("cachyos-kernel:")
                    else ()
                )
                by_base[
                    notes_base or base, u.old_pkgver, u.new_pkgver, package_releases
                ].append(u)

    return by_base, inherited_groups


def _index_package_groups(version_updates, groups, bases, sources, inherited_groups):
    by_group = defaultdict(list)
    plasma_desktop = defaultdict(list)
    gear_notes_members = defaultdict(list)
    for u in version_updates:
        group = groups.get(u.name)
        if u.known:
            source = sources.get(u.name, "")
            if u.category == "desktop" and group == "plasma" and not source:
                plasma_desktop[u.old_pkgver, u.new_pkgver].append(u)
            if (
                group == "kde-applications"
                and u.category != "system"
                and (not source or source.startswith("link:"))
            ):
                gear_notes_members[u.old_pkgver, u.new_pkgver].append(u.name)
            continue
        if not group:
            inherited = inherited_groups.get(
                (bases.get(u.name), u.old_pkgver, u.new_pkgver), set()
            )
            group = next(iter(inherited)) if len(inherited) == 1 else None
        if group:
            by_group[group, u.old_pkgver, u.new_pkgver].append(u)

    return by_group, plasma_desktop, gear_notes_members


def detect_group_rebuilds(
    updates: list[PackageUpdate],
    groups: dict[str, str],
    bases: dict[str, str],
) -> list[tuple[str, list[PackageUpdate]]]:
    by_group: dict[tuple[str, str, str, str], list[PackageUpdate]] = defaultdict(list)
    for update in updates:
        if (
            update.flatpak_ref
            or update.known
            or update.change_type is not ChangeType.REBUILD
        ):
            continue
        base = bases.get(update.name, "")
        group = base if base == "vlc" else groups.get(update.name) or groups.get(base)
        if group:
            key = (group, update.new_pkgver, update.old_pkgrel, update.new_pkgrel)
            by_group[key].append(update)
    return [
        (key[0], members)
        for key, members in by_group.items()
        if len(members) >= MIN_GROUP_SIZE
    ]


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

    if direct := _direct_notes(u, raw_source):
        return direct
    if not raw_source.startswith(REPOSITORY_SOURCE_PREFIXES):
        entry = cache.get(u.name)
        if (
            u.name not in discovery_errors
            and entry
            and entry.get("repo")
            and is_trustworthy(entry.get("confidence", ""))
        ):
            raw_source = f"github:{entry['repo']}"
        else:
            return _fallback_notes(
                u, entry, discovery_errors.get(u.name), token, notes_cache
            )

    settings = (
        load_release_notes_settings(u.name) if u.name in sources or u.known else {}
    )
    return _repository_notes(
        u,
        raw_source,
        token,
        settings.get("file"),
        notes_cache,
        prefer_file=settings.get("prefer") == "file",
    )


def _direct_notes(u: PackageUpdate, raw_source: str) -> dict | None:
    if revision := dated_git_revision(u.new_pkgver):
        repo = (
            raw_source.removeprefix("github:")
            if raw_source.startswith("github:")
            else ""
        )
        url = f"https://github.com/{repo}/commit/{revision}" if repo else ""
        return {"type": "snapshot", "url": url}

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


def _fallback_notes(
    u: PackageUpdate,
    entry: dict | None,
    error: str | None,
    token: str | None,
    notes_cache: ReleaseNotesCache | None,
) -> dict:
    if u.known and u.category == "development" and u.name.startswith("python-"):
        notes_file = load_release_notes_settings(u.name).get("file")
        key = ("pypi", u.name, notes_file, u.old_pkgver, u.new_pkgver)
        notes = _cached_notes(
            notes_cache, key, partial(_fetch_pypi_notes, u, token, notes_file)
        )
        if notes is not None:
            return notes
    if error:
        return notes_diagnostic("unavailable", error)
    if entry and entry.get("repo"):
        return notes_diagnostic(
            "unverified_source",
            f"Repositorio localizado sin confirmar como fuente oficial "
            f"({entry['repo']}).",
        )
    return notes_diagnostic("unknown_source", "Fuente oficial sin identificar.")


def _fetch_pypi_notes(
    u: PackageUpdate, token: str | None, notes_file: str | None
) -> dict | None:
    version = u.new_pkgver.split(":")[-1]
    release = pypi.find_release(u.name.removeprefix("python-"), version)
    if release is None:
        return None
    url, source = release
    missing = notes_diagnostic(
        "version_missing",
        "Versión publicada en PyPI. Sin notas verificadas para esta versión.",
    )
    missing["url"] = url
    if not source:
        return missing

    notes = _repository_notes(u, source, token, notes_file, None)
    if notes and (
        notes["type"] in {"text", "link"}
        or (notes["type"] == "range" and notes["target_found"])
    ):
        return notes
    if notes and notes["type"] == "range":
        return {**notes, "fallback": _pypi_fallback(notes["fallback"], missing)}
    return _pypi_fallback(notes, missing)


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


def classify_updates(updates: list[PackageUpdate], seen: set[str]) -> None:
    packages_map = load_packages_map()
    for u in updates:
        if u.flatpak_ref:
            default_category = (
                "flatpak-runtimes" if u.flatpak_kind == "runtime" else "applications"
            )
        else:
            default_category = "system"
        u.category = packages_map.get(u.name, default_category)
        u.known = u.name in packages_map
        u.is_new = u.name not in seen
