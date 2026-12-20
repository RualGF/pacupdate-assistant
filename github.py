import json
import re
import shlex
from urllib.parse import quote, urlencode, urlsplit

from release_notes import (
    NotesLookupError,
    combine_version_notes,
    earlier_release_notes,
    fetch_notes_response,
    find_file_notes,
    matching_tag,
    notes_diagnostic,
    notes_objects,
    published_notes,
    range_start,
    resolve_tag_notes,
    validate_release,
)

REPO_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+")
PROJECT_URL = re.compile(
    r"^(?:git\+)?https?://github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?"
    r"(?:[/?#]|$)",
    re.IGNORECASE,
)


def _primary_repo(value: str, variables: dict[str, str]) -> str | None:
    for key, url in variables.items():
        value = value.replace("${" + key + "}", url)
        value = re.sub(r"\$" + key + r"\b", lambda _, v=url: v, value)
    link = value.split("::")[-1]
    match = PROJECT_URL.match(link)
    if not match or not REPO_NAME.fullmatch(match[1]):
        return None
    tail = link[match.end() :]
    if tail.startswith(("pull/", "issues/", "commit/")) or link.endswith(
        (".patch", ".diff")
    ):
        return None
    return match[1]


def _extract_repo(pkgbuild_text: str) -> str | None:
    """Lee asignaciones literales sin ejecutar el PKGBUILD ni recorrer dependencias."""
    variables = {}
    for key, value in re.findall(
        r"^(url|_url)\s*=\s*(.+)$", pkgbuild_text, re.MULTILINE
    ):
        try:
            values = shlex.split(value, comments=True)
        except ValueError:
            continue
        if len(values) == 1:
            variables[key] = values[0]
    if repo := _primary_repo(variables.get("url", ""), {}):
        return repo
    candidates = set()
    for match in re.finditer(r"^source(?:_\w+)?\s*=\s*\(", pkgbuild_text, re.MULTILINE):
        # Solo el primer elemento de cada array. Un parche o submódulo
        # posterior puede pertenecer a otro proyecto.
        lexer = shlex.shlex(
            pkgbuild_text[match.end() :], posix=True, punctuation_chars=")"
        )
        lexer.whitespace_split = True
        try:
            first = next(lexer, "")
        except ValueError:
            continue
        if repo := _primary_repo(first, variables):
            candidates.add(repo)
    return next(iter(candidates)) if len(candidates) == 1 else None


def _fetch(url: str, headers: dict) -> str | None:
    host = urlsplit(url).hostname
    services = {"aur.archlinux.org": "AUR", "gitlab.archlinux.org": "GitLab de Arch"}
    response = fetch_notes_response(url, services.get(host, "GitHub"), headers=headers)
    return response.text if response is not None else None


def discover_github_repo(
    pkgname: str, pkgbase: str, is_foreign: bool, installed_from: str
) -> str | None:
    candidates = []
    if is_foreign:
        candidates.append(
            f"https://aur.archlinux.org/cgit/aur.git/plain/PKGBUILD?h={pkgbase}"
        )
    else:
        if installed_from.startswith("cachyos"):
            candidates.append(
                f"https://raw.githubusercontent.com/CachyOS/CachyOS-PKGBUILDS/master/{pkgbase}/PKGBUILD"
            )
        candidates.append(
            f"https://gitlab.archlinux.org/archlinux/packaging/packages/{pkgbase}/-/raw/main/PKGBUILD"
        )

    failure = None
    for url in candidates:
        try:
            text = _fetch(url, headers={})
            if text and text.lstrip().lower().startswith(("<!doctype html", "<html")):
                raise NotesLookupError(
                    f"{urlsplit(url).hostname} devolvió HTML en lugar del PKGBUILD."
                )
        except NotesLookupError as error:
            failure = error
            continue
        # Una receta propia de CachyOS puede ser un metapaquete sin descargas.
        if text and re.search(r"^pkg(?:name|base)=", text, re.MULTILINE):
            return _extract_repo(text)
    if failure is not None:
        raise failure
    return None


def repository_details(repo: str, token: str | None) -> dict | None:
    """GitHub devuelve el nombre actual también tras un traslado."""
    if not REPO_NAME.fullmatch(repo):
        return None
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    data = _fetch_json(f"https://api.github.com/repos/{repo}", headers)
    if data is None:
        return None
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("full_name"), str)
        or not REPO_NAME.fullmatch(data["full_name"])
        or not isinstance(data.get("archived"), bool)
    ):
        raise NotesLookupError("GitHub devolvió metadatos de repositorio inesperados.")
    return data


def matches_package(repo: str, pkgname: str) -> bool:
    owner, project = repo.casefold().split("/")
    package = (
        pkgname.casefold()
        .replace("_", "-")
        .removeprefix("lib32-")
        .removeprefix("python-")
        .removesuffix("-git")
        .removesuffix("-bin")
    )
    project = project.replace("_", "-")
    return package in {
        project,
        f"{owner}-{project}",
        project.removesuffix("-releases"),
        project + "-rasterbar",
    }


def verify_repo(
    repo: str, pkgname: str, known_version: str | None, token: str | None
) -> dict:
    checks = {"name_similarity": matches_package(repo, pkgname), "version_found": False}
    if known_version and checks["name_similarity"]:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        version_core = known_version.rsplit("-", 1)[0].split(":")[-1]
        api = f"https://api.github.com/repos/{repo}"
        checks["version_found"] = bool(
            _find_tag(api, repo.split("/")[-1], version_core, headers)
        )
    checks["confidence"] = (
        "high" if checks["name_similarity"] and checks["version_found"] else "low"
    )
    return checks


def is_trustworthy(confidence: str) -> bool:
    return confidence == "high"


def _fetch_json(url: str, headers: dict):
    text = _fetch(url, headers)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError as error:
        raise NotesLookupError(
            "GitHub devolvió una respuesta JSON inválida."
        ) from error
    if data is None:
        raise NotesLookupError("GitHub devolvió una respuesta vacía.")
    return data


def _cachyos_kernel_metadata(base: str, version: str, headers: dict) -> str | None:
    path = f"{base}/.SRCINFO"
    raw_url = "https://raw.githubusercontent.com/CachyOS/linux-cachyos"

    def matching_metadata(ref: str) -> str | None:
        metadata = _fetch(f"{raw_url}/{ref}/{path}", {})
        if metadata is None:
            return None
        fields = dict(
            re.findall(r"^\s*(pkgbase|pkgver|pkgrel) = (\S+)$", metadata, re.MULTILINE)
        )
        if (
            fields.get("pkgbase") == base
            and f"{fields.get('pkgver')}-{fields.get('pkgrel')}" == version
        ):
            return metadata
        return None

    if metadata := matching_metadata("master"):
        return metadata

    # Los mirrors pueden ofrecer una compilación anterior a la de master.
    query = urlencode({"path": path, "per_page": 10})
    history = _fetch_json(
        f"https://api.github.com/repos/CachyOS/linux-cachyos/commits?{query}", headers
    )
    if history is not None:
        for item in notes_objects(history, "sha", "GitHub"):
            if not re.fullmatch(r"[a-f0-9]{40}", item["sha"]):
                continue
            if metadata := matching_metadata(item["sha"]):
                return metadata
    return None


def _cachyos_kernel_changes(body: str | None) -> str | None:
    if body is not None and not isinstance(body, str):
        raise NotesLookupError(
            "GitHub devolvió notas inesperadas para el kernel de CachyOS."
        )
    body = (body or "").replace("\r\n", "\n")
    heading = re.search(
        r"^(#{1,6})[ \t]+Changes since\b[^\n]*\n", body, re.MULTILINE | re.IGNORECASE
    )
    if heading is None:
        return None
    section = body[heading.end() :]
    next_heading = re.search(rf"^#{{1,{len(heading[1])}}}[ \t]+", section, re.MULTILINE)
    if next_heading:
        section = section[: next_heading.start()]
    return published_notes(section)


KERNEL_REPO = "CachyOS/linux"
KERNEL_TAG_PATTERN = r"cachyos-(\d+\.\d+\.\d+)-(\d+)"


def _kernel_source_tag(
    base: str, new_version: str, headers: dict
) -> tuple[str, str, str] | None:
    metadata = _cachyos_kernel_metadata(base, new_version, headers)
    if metadata is None:
        return None

    source = re.search(
        rf"^\s*source = https://github\.com/{KERNEL_REPO}/releases/download/({KERNEL_TAG_PATTERN})/\1\.tar\.gz$",
        metadata,
        re.MULTILINE,
    )
    if not source or source[2] != new_version.rpartition("-")[0]:
        return None

    return source.groups()


def fetch_cachyos_kernel_notes(
    base: str, old_version: str, new_version: str, token: str | None
) -> dict:
    missing = notes_diagnostic(
        "version_missing", "Sin notas de CachyOS verificadas para este cambio."
    )
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    source = _kernel_source_tag(base, new_version, headers)
    if source is None:
        return missing
    tag, version, revision = source
    old_pkgver, _, old_pkgrel = old_version.rpartition("-")
    same_version = old_pkgver == version
    if same_version and (
        not old_pkgrel.isdecimal() or int(revision) <= int(old_pkgrel)
    ):
        return missing

    api = f"https://api.github.com/repos/{KERNEL_REPO}"
    target_tag = tag
    fallback = missing
    entries = []
    while True:
        release = _release_by_tag(api, tag, headers)
        if release is None or release.get("draft") or release.get("prerelease"):
            break
        raw_body = release.get("body")
        url = f"https://github.com/{KERNEL_REPO}/releases/tag/{tag}"
        body = _cachyos_kernel_changes(raw_body)
        if body:
            entries.append(
                {
                    "type": "text",
                    "body": body,
                    "version": tag.removeprefix("cachyos-"),
                    "url": url,
                }
            )
        elif tag == target_tag:
            fallback = {
                **notes_diagnostic(
                    "version_missing",
                    "Publicación de CachyOS localizada sin resumen de cambios.",
                ),
                "url": url,
            }
        previous = re.search(
            rf"^Previous release: `{KERNEL_TAG_PATTERN}`\s*$",
            raw_body or "",
            re.MULTILINE,
        )
        if not same_version or not previous or previous[1] != version:
            break
        previous_revision = int(previous[2])
        if not int(old_pkgrel) < previous_revision < int(revision):
            break
        revision = previous[2]
        tag = f"cachyos-{version}-{revision}"

    target_found = bool(
        entries and entries[0]["version"] == target_tag.removeprefix("cachyos-")
    )
    if entries and (len(entries) > 1 or not target_found):
        return {
            "type": "range",
            "entries": entries,
            "fallback": None if target_found else fallback,
            "target_found": target_found,
        }
    return entries[0] if entries else fallback


def _lookup_releases(
    api: str, project: str, version: str, old: str | None, headers: dict
):
    """Prueba primero la etiqueta exacta y conserva sus notas si falla el listado."""
    checked_tags = set()
    release = None
    direct_error = None
    try:
        for candidate in (f"v{version}", version):
            release = _release_by_tag(api, candidate, headers)
            checked_tags.add(candidate)
            if release is not None:
                break
    except NotesLookupError as error:
        direct_error = error

    if release is not None and (not old or _consecutive_patch(old, version)):
        return release, {}, checked_tags
    try:
        releases = _fetch_json(f"{api}/releases?per_page=100", headers)
        if releases is None:
            return (release, {}, checked_tags) if release is not None else None
        releases = notes_objects(releases, "tag_name", "GitHub")
        earlier = earlier_release_notes(
            releases,
            project,
            old,
            version,
            "body",
            lambda item: item.get("html_url") or "",
        )
        if release is None:
            release = next(
                (
                    item
                    for item in releases
                    if matching_tag(item["tag_name"], version, project)
                ),
                None,
            )
        return release, earlier, checked_tags
    except NotesLookupError as error:
        if release is not None:
            return release, {}, checked_tags
        if direct_error is not None:
            raise direct_error from error
        raise


def fetch_release_notes(
    repo: str,
    version: str,
    token: str | None,
    notes_file: str | None = None,
    *,
    old_version: str | None = None,
    prefer_file: bool = False,
) -> dict | None:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    old = range_start(old_version, version)
    version = version.split(":")[-1]
    if not version:
        return None
    project = repo.rsplit("/", 1)[-1]
    api = f"https://api.github.com/repos/{repo}"
    web = f"https://github.com/{repo}"

    try:
        lookup = _lookup_releases(api, project, version, old, headers)
    except NotesLookupError as error:
        return error.as_result()
    if lookup is None:
        return notes_diagnostic(
            "repository_missing", "El repositorio de GitHub no está accesible."
        )
    release, earlier, checked_tags = lookup
    tag = release["tag_name"] if release else None
    try:
        if tag is None:
            tag = _find_tag(api, project, version, headers)
            if tag and tag not in checked_tags:
                release = _release_by_tag(api, tag, headers)
    except NotesLookupError as error:
        diagnostic = error.as_result()
        if tag is not None:
            diagnostic["url"] = f"{web}/tree/{quote(tag, safe='')}"
        return combine_version_notes(version, diagnostic, earlier)
    if not tag:
        missing = notes_diagnostic(
            "version_missing",
            "GitHub no muestra una publicación ni una etiqueta para esta versión.",
        )
        return combine_version_notes(version, missing, earlier)

    ref = quote(tag, safe="")
    url = (release or {}).get("html_url") or f"{web}/tree/{ref}"
    body = (release or {}).get("body")

    def read_notes():
        return find_file_notes(
            version,
            notes_file,
            lambda: _list_files(api, ref, headers),
            lambda path: _fetch(
                f"{api}/contents/{quote(path)}?{urlencode({'ref': tag})}",
                {**headers, "Accept": "application/vnd.github.raw+json"},
            ),
            lambda path: f"{web}/blob/{ref}/{quote(path)}",
            old_version=old,
            section_url=_markdown_section_url if prefer_file else None,
        )

    return resolve_tag_notes(
        version, url, body, earlier, read_notes, prefer_file=prefer_file
    )


def _list_files(api: str, ref: str, headers: dict):
    tree = _fetch_json(f"{api}/git/trees/{ref}?recursive=1", headers)
    if tree is None:
        return []
    if not isinstance(tree, dict):
        raise NotesLookupError("GitHub devolvió un árbol de archivos inesperado.")
    files = notes_objects(tree.get("tree"), "path", "GitHub")
    paths = []
    for item in files:
        if item.get("type") != "blob":
            continue
        size = item.get("size", 0)
        if not isinstance(size, int) or size < 0:
            raise NotesLookupError("GitHub devolvió un tamaño de archivo inválido.")
        if size <= 1_000_000:
            paths.append(item["path"])
    return paths


def _markdown_section_url(url: str, title: str) -> str:
    anchor = re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
    return f"{url}#{quote(anchor)}" if anchor else url


def _consecutive_patch(old: str, new: str) -> bool:
    if not all(
        re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) for version in (old, new)
    ):
        return False
    old_series, old_patch = old.rsplit(".", 1)
    new_series, new_patch = new.rsplit(".", 1)
    return old_series == new_series and int(new_patch) == int(old_patch) + 1


def _release_by_tag(api: str, tag: str, headers: dict) -> dict | None:
    release = _fetch_json(f"{api}/releases/tags/{quote(tag, safe='')}", headers)
    return validate_release(release, tag, "GitHub")


def _find_tag(api: str, project: str, version: str, headers: dict) -> str | None:
    tags = _fetch_json(f"{api}/tags?per_page=100", headers)
    if tags is not None:
        for item in notes_objects(tags, "name", "GitHub"):
            if matching_tag(item["name"], version, project):
                return item["name"]

    for candidate in (f"v{version}", version):
        ref = _fetch_json(f"{api}/git/ref/tags/{quote(candidate, safe='')}", headers)
        if ref is not None:
            if not isinstance(ref, dict) or ref.get("ref") != f"refs/tags/{candidate}":
                raise NotesLookupError("GitHub devolvió una referencia inesperada.")
            return candidate
    return None
