from urllib.parse import quote, urlencode

from release_notes import (
    NotesLookupError,
    combine_version_notes,
    earlier_release_notes,
    fetch_notes_response,
    find_file_notes,
    matching_tag,
    notes_diagnostic,
    notes_objects,
    range_start,
    resolve_tag_notes,
    validate_release,
)


def _fetch(url: str, *, raw: bool = False):
    response = fetch_notes_response(url, "GitLab")
    if response is None:
        return None
    if raw:
        return response.text
    try:
        data = response.json()
    except ValueError as error:
        raise NotesLookupError(
            "GitLab devolvió una respuesta JSON inválida."
        ) from error
    if data is None:
        raise NotesLookupError("GitLab devolvió una respuesta vacía.")
    return data


def repository_details(project: str) -> dict | None:
    data = _fetch(f"https://gitlab.com/api/v4/projects/{quote(project, safe='')}")
    if data is None:
        return None
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("path_with_namespace"), str)
        or not isinstance(data.get("archived"), bool)
    ):
        raise NotesLookupError("GitLab devolvió metadatos de proyecto inesperados.")
    return {"full_name": data["path_with_namespace"], "archived": data["archived"]}


def fetch_release_notes(
    project_path: str,
    version: str,
    host: str = "gitlab.com",
    notes_file: str | None = None,
    *,
    old_version: str | None = None,
) -> dict | None:
    old = range_start(old_version, version)
    version = version.split(":")[-1]
    project = project_path.rsplit("/", 1)[-1]
    api = f"https://{host}/api/v4/projects/{quote(project_path, safe='')}"
    web = f"https://{host}/{project_path}/-"

    if not version:
        return None
    try:
        releases = _fetch(f"{api}/releases?per_page=100")
        if releases is None:
            return notes_diagnostic(
                "repository_missing", "El repositorio de GitLab no está accesible."
            )
        releases = notes_objects(releases, "tag_name", "GitLab")
    except NotesLookupError as error:
        return error.as_result()
    earlier = earlier_release_notes(
        releases,
        project,
        old,
        version,
        "description",
        lambda item: f"{web}/releases/{quote(item['tag_name'], safe='')}",
    )
    release = next(
        (item for item in releases if matching_tag(item["tag_name"], version, project)),
        None,
    )
    tag = release["tag_name"] if release else None
    try:
        if tag is None:
            query = urlencode({"search": version, "per_page": 100})
            tags = _fetch(f"{api}/repository/tags?{query}")
            tags = notes_objects(tags, "name", "GitLab") if tags is not None else []
            tag = next(
                (
                    item["name"]
                    for item in tags
                    if matching_tag(item["name"], version, project)
                ),
                None,
            )
            if tag:
                release = _fetch(f"{api}/releases/{quote(tag, safe='')}")
                validate_release(release, tag, "GitLab")
    except NotesLookupError as error:
        diagnostic = error.as_result()
        if tag is not None:
            diagnostic["url"] = f"{web}/tags/{quote(tag, safe='')}"
        return combine_version_notes(version, diagnostic, earlier)
    if not tag:
        missing = notes_diagnostic(
            "version_missing",
            "GitLab no muestra una publicación ni una etiqueta para esta versión.",
        )
        return combine_version_notes(version, missing, earlier)

    ref = quote(tag, safe="")
    url = f"{web}/releases/{ref}" if release else f"{web}/tags/{ref}"
    body = (release or {}).get("description")

    def read_notes():
        query = urlencode({"ref": tag})
        return find_file_notes(
            version,
            notes_file,
            lambda: _list_files(api, tag),
            lambda path: _fetch(
                f"{api}/repository/files/{quote(path, safe='')}/raw?{query}",
                raw=True,
            ),
            lambda path: f"{web}/blob/{ref}/{quote(path)}",
            old_version=old,
        )

    return resolve_tag_notes(version, url, body, earlier, read_notes)


def _list_files(api: str, tag: str):
    for page in range(1, 4):
        query = urlencode(
            {"ref": tag, "recursive": "true", "per_page": 100, "page": page}
        )
        items = _fetch(f"{api}/repository/tree?{query}")
        items = notes_objects(items, "path", "GitLab") if items is not None else []
        yield from (item["path"] for item in items if item.get("type") == "blob")
        if len(items) < 100:
            break
