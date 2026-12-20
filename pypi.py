import re
from urllib.parse import quote, urlsplit

from release_notes import NotesLookupError, fetch_notes_response


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def repository_source(url: str) -> str | None:
    try:
        link = urlsplit(url)
    except ValueError:
        return None
    if link.scheme not in {"https", "http"}:
        return None

    host = link.netloc.lower()
    if host == "github.com":
        path = "/".join(link.path.strip("/").split("/")[:2])
        if path.split("/")[0].lower() in {
            "orgs",
            "sponsors",
            "users",
            "topics",
            "marketplace",
            "features",
            "settings",
            "login",
            "search",
        }:
            return None
        kind = "github"
    elif host == "gitlab.com":
        path = link.path.strip("/").split("/-/", 1)[0]
        kind = "gitlab"
    else:
        return None

    parts = path.removesuffix(".git").split("/")
    if len(parts) >= 2 and all(
        re.fullmatch(r"[A-Za-z0-9_.-]+", part) and part not in {".", ".."}
        for part in parts
    ):
        return f"{kind}:{'/'.join(parts)}"
    return None


def project_source(links: dict) -> str | None:
    for labels in (
        {
            "source",
            "sourcecode",
            "sourcerepository",
            "repository",
            "code",
            "github",
            "gitlab",
        },
        {"changelog", "changes", "releasenotes"},
        {"homepage", "home"},
    ):
        sources = {
            source
            for label, url in links.items()
            if isinstance(label, str)
            and re.sub(r"[^a-z]", "", label.lower()) in labels
            and isinstance(url, str)
            and (source := repository_source(url))
        }
        if sources:
            return next(iter(sources)) if len(sources) == 1 else None
    return None


def find_release(project: str, version: str) -> tuple[str, str | None] | None:
    project = _normalize_name(project)
    path = f"{quote(project, safe='')}/{quote(version, safe='')}"
    response = fetch_notes_response(f"https://pypi.org/pypi/{path}/json", "PyPI")
    if response is None:
        return None
    try:
        data = response.json()
    except ValueError as error:
        raise NotesLookupError("PyPI devolvió una respuesta JSON inválida.") from error
    info = data.get("info") if isinstance(data, dict) else None
    if (
        not isinstance(info, dict)
        or not isinstance(info.get("name"), str)
        or not isinstance(info.get("version"), str)
    ):
        raise NotesLookupError("PyPI devolvió metadatos de publicación inesperados.")
    if _normalize_name(info["name"]) != project or info["version"] != version:
        return None

    release_url = f"https://pypi.org/project/{path}/"
    links = info.get("project_urls") or {}
    if not isinstance(links, dict):
        raise NotesLookupError("PyPI devolvió enlaces de proyecto inesperados.")

    return release_url, project_source(links)
