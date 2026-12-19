import re
from collections import defaultdict

from rich.console import Console
from rich.emoji import Emoji
from rich.markdown import Markdown

from cache import ReleaseNotesCache, load_github_repo_cache
from config import load_aliases, load_github_token
from models import ChangeType, PackageUpdate, VersionBump
from pacman import get_package_info
from release_notes import KDE_GEAR_CHANGELOG, NotesLookupError, get_kde_gear_sections
from updater import resolve_one_changelog, shared_notes_parent

console = Console(force_terminal=True)

CATEGORY_TITLES = {
    "applications": "📱 Aplicaciones",
    "desktop": "🖥️ Entorno de escritorio",
    "terminals": "⌨️ Terminales y shells",
    "development": "💻 Programación",
    "gaming": "🎮 Juegos y compatibilidad",
    "tools": "🛠️ Herramientas del sistema",
    "drivers": "🔌 Kernel y controladores",
    "flatpak-runtimes": "🧩 Runtimes y extensiones Flatpak",
    "libraries": "🔧 Bibliotecas",
    "system": "⚙️  Sistema",
}
PLASMA_CHANGELOG = (
    "https://kde.org/announcements/changelogs/plasma/{major}/{old}-{new}/"
)
GROUP_TITLES = {
    "kf6": "KDE Frameworks",
    "kde-applications": "KDE Gear",
    "qt6": "Qt 6",
    "gcc": "GCC",
    "gtk4": "GTK 4",
    "mariadb": "MariaDB",
    "pipewire": "PipeWire (audio y vídeo)",
    "vlc": "VLC",
}
GROUP_DESCRIPTIONS = {"linux-tools": "Herramientas del kernel Linux"}
KDE_GEAR_SECTION_NAMES = {"kdeconnect": "kdeconnect-kde"}
GROUP_URLS = {
    "kf6": "https://kde.org/announcements/frameworks/{major}/{version}/",
    "kde-applications": "https://kde.org/es/announcements/gear/{version}/",
    "qt6": "https://code.qt.io/cgit/qt/qtreleasenotes.git/about/qt/{version}/release-note.md",
}

BUMP_ICONS = {
    VersionBump.MAJOR: "🔴 ",  # se deja un espacio al final para que no quede pegado
    VersionBump.SNAPSHOT: "🌀 ",  # el nombre del paquete
}

REFERENCE_RE = re.compile(r"^\[(\w+)\]:\s*(\S+)", re.MULTILINE)
RST_ANCHOR_RE = re.compile(r"^[ \t]*\.\. _[^:\n]+:[ \t]*(?:\n|$)", re.MULTILINE)
RST_ROLE_RE = re.compile(r":(?:[a-z][\w-]*:)+`([^`\n]+)`")
NOTES_PREVIEW_LIMIT = 550


def _rst_preview(body: str) -> str:
    def role_label(match: re.Match[str]) -> str:
        label = match[1]
        if label.endswith(">") and " <" in label:
            label = label.rsplit(" <", 1)[0].strip()
        elif label.startswith("~"):
            label = label[1:].rsplit(".", 1)[-1]
        return f"`{label}`"

    return RST_ROLE_RE.sub(role_label, RST_ANCHOR_RE.sub("", body)).strip()


def safe_markdown_preview(body: str, limit: int = NOTES_PREVIEW_LIMIT) -> str:
    if len(body) <= limit:
        return body
    references = REFERENCE_RE.findall(body)
    marker = "\n…"
    end = limit - len(marker)
    cut = body.rfind("\n", 0, end + 1)
    preview = body[: cut if cut > 0 else end] + marker
    if references:
        preview += "\n\n" + "\n".join(f"[{key}]: {url}" for key, url in references)
    return preview


def display_name(pkg_name: str, aliases: dict[str, str]) -> str:
    return aliases.get(pkg_name, pkg_name)


def _print_header(title: str) -> None:
    rule = "─" * 50
    console.print(rule, style="bold")
    console.print(title, style="bold")
    console.print(rule, style="bold")


def _update_name(u: PackageUpdate, aliases: dict[str, str]) -> str:
    name = display_name(u.name, aliases)
    if not u.flatpak_ref:
        return name
    if u.flatpak_kind == "runtime" and not u.known:
        name = aliases.get(u.name, u.flatpak_name or u.name)
    labels = {"user": "usuario", "system": "sistema"}
    scope = labels.get(u.flatpak_installation, u.flatpak_installation)
    return f"{name} (Flatpak · {scope})"


def _print_gear_notes(u: PackageUpdate, sections: dict[str, set[str]]) -> None:
    version = u.new_pkgver.split(":")[-1]
    if version not in sections:
        try:
            sections[version] = get_kde_gear_sections(version)
        except NotesLookupError:
            sections[version] = set()
    section = KDE_GEAR_SECTION_NAMES.get(u.name, u.name)
    if section in sections[version]:
        url = KDE_GEAR_CHANGELOG.format(version=version)
        console.print(
            f"   📝 Notas de la aplicación: {url}#{section}", style="dim", markup=False
        )
    else:
        console.print(
            "   📝 Changelog completo en el bloque KDE Gear.", style="dim", markup=False
        )


def _print_version_notes(notes: dict, version: str, urls: set[str]) -> None:
    url = notes["url"]
    label = f"Notas de la versión {version}"
    body = notes.get("body", "")
    if body and re.search(r"\.rst(?:[?#]|$)", url, re.IGNORECASE):
        body = _rst_preview(body)
    if notes["type"] == "text" and (len(body) <= NOTES_PREVIEW_LIMIT or not url):
        console.print(f"   📝 [bold]{label}[/bold]")
        preview = Markdown(safe_markdown_preview(body))
        for block in preview.parsed:
            for token in block.children or ():
                if token.type == "text":
                    token.content = Emoji.replace(token.content)
        console.print(preview)
        if url and url not in urls:
            console.print(f"   {url}", style="dim", markup=False)
    elif url:
        display = (
            f"{label}: {url}" if url not in urls else f"{label} (enlace compartido)"
        )
        console.print(f"   📝 {display}", style="dim", markup=False)
    urls.add(url)


def _print_changelog(changelog: dict | None, u: PackageUpdate, parent: str) -> None:
    if changelog and changelog["type"] == "range":
        console.print("   📝 [bold]Notas identificadas en el salto:[/bold]")
        urls = set()
        for entry in changelog["entries"]:
            _print_version_notes(entry, entry["version"], urls)
        if changelog["target_found"]:
            return
        changelog = changelog["fallback"]

    if not changelog:
        if u.change_type is ChangeType.VERSION and not parent:
            console.print(
                "   [dim]Notas oficiales sin confirmar para esta versión.[/dim]"
            )
        return
    _print_note_result(changelog, u.new_pkgver.split(":")[-1])


def _print_note_result(changelog: dict, version: str) -> None:
    if changelog["type"] in {"text", "link"}:
        _print_version_notes(changelog, changelog.get("version", version), set())
    elif changelog["type"] == "general":
        console.print(f"   [dim]📝 Changelog general: {changelog['url']}[/dim]")
    elif changelog["type"] == "source":
        console.print(f"   [dim]📝 Fuente general: {changelog['url']}[/dim]")
    elif changelog["type"] == "snapshot":
        console.print("   [dim]Instantánea de desarrollo.[/dim]")
        if changelog["url"]:
            console.print(
                f"   Referencia de la revisión: {changelog['url']}",
                style="dim",
                markup=False,
            )
    elif changelog["type"] in {"reference", "diagnostic"}:
        message = changelog.get("message", "Versión localizada sin notas oficiales.")
        if changelog.get("reason") == "unavailable":
            message = f"⚠ Consulta de notas incompleta. {message}"
        console.print(f"   {message}", style="dim", markup=False)
        if changelog.get("url"):
            console.print(f"   [dim]Referencia de la versión: {changelog['url']}[/dim]")


def _related_key(u: PackageUpdate, name: str) -> tuple[str, ...]:
    if u.change_type is ChangeType.REBUILD:
        return name, u.old_version, u.new_version
    return name, u.new_pkgver


def _group_related(visible: list[PackageUpdate], sources: dict, package_bases: dict):
    parents = {
        _related_key(u, u.name)
        for u in visible
        if not u.flatpak_ref and not shared_notes_parent(sources.get(u.name, ""))
    }
    related = defaultdict(list)
    individual = []
    for u in visible:
        source = sources.get(u.name, "")
        parent = shared_notes_parent(source)
        if u.change_type is ChangeType.REBUILD:
            base = package_bases.get(u.name, "")
            shares_base = (
                base
                and base != u.name
                and (parent == base or (source and source == sources.get(base)))
            )
            parent = base if shares_base else ""
        key = _related_key(u, parent)
        if parent and not u.flatpak_ref and key in parents:
            related[key].append(u)
        else:
            individual.append(u)
    return individual, related


def _print_related(u: PackageUpdate, related: dict, aliases: dict) -> None:
    if u.flatpak_ref:
        return
    companions = related.get(_related_key(u, u.name), [])
    if u.change_type is ChangeType.REBUILD:
        if companions:
            names = ", ".join(
                display_name(companion.name, aliases) for companion in companions
            )
            console.print(f"   Incluye: {names}", style="dim", markup=False)
    else:
        for companion in companions:
            name = display_name(companion.name, aliases)
            console.print(
                f"   Incluye: {name} {companion.old_pkgver} → {companion.new_pkgver}",
                style="dim",
                markup=False,
            )


def _print_plasma(rel: dict, aliases: dict) -> None:
    marker = BUMP_ICONS.get(rel["bump"], "🟢 ")
    console.print(
        f"{marker}Paquetes de Plasma {rel['old']} → {rel['new']} "
        f"({rel['count']} paquetes)"
    )
    if highlighted := rel.get("highlighted"):
        names = ", ".join(display_name(name, aliases) for name in highlighted)
        console.print(f"   Incluye: {names}", style="dim", markup=False)
    old, new = rel["old"].split(":")[-1], rel["new"].split(":")[-1]
    major = new.split(".", 1)[0]
    console.print(
        f"   [dim]Anuncio: https://kde.org/es/announcements/plasma/{major}/{new}/[/dim]"
    )
    url = PLASMA_CHANGELOG.format(major=major, old=old, new=new)
    console.print(f"   [dim]Changelog: {url}[/dim]")


def _print_rebuilds(updates, group_rebuilds, grouped_rebuilds, aliases) -> None:
    hidden = [
        u
        for u in updates
        if u.change_type is ChangeType.REBUILD
        and not u.visible
        and u.name not in grouped_rebuilds
    ]
    if group_rebuilds or hidden:
        console.print(f"[bold]{'─' * 50}[/bold]")
        console.print("[dim]⚙️  Rebuilds (solo cambia el empaquetado):[/dim]")
        for group, members in group_rebuilds:
            sample = members[0]
            title = GROUP_TITLES.get(group, group)
            console.print(
                f"   {title} {sample.new_pkgver} · {len(members)} paquetes "
                f"(pkgrel {sample.old_pkgrel}→{sample.new_pkgrel})",
                style="dim",
                markup=False,
            )
        if hidden:
            console.print(
                "[dim]"
                + ", ".join(display_name(u.name, aliases) for u in hidden)
                + "[/dim]"
            )


class _Report:
    """Estado compartido por los paquetes de un solo informe."""

    def __init__(
        self, sources, pkg_info, discovery_errors, notes_cache, group_releases, related
    ):
        self.sources = sources
        self.pkg_info = pkg_info
        self.discovery_errors = discovery_errors
        self.notes_cache = notes_cache
        self.related = related
        self.cache = load_github_repo_cache()
        self.token = load_github_token()
        self.aliases = load_aliases()
        self.shown_notes: dict[tuple[str, str], list[tuple[dict, str]]] = defaultdict(
            list
        )
        self.gear_notes = {
            (name, release["old"], release["new"])
            for release in group_releases
            for name in release.get("notes_members", [])
        }
        self.gear_sections: dict[str, set[str]] = {}

    def _print_update_detail(
        self, u: PackageUpdate, *, show_description: bool = True, group_title: str = ""
    ) -> None:
        python_in_development = (
            u.category == "development"
            and not u.flatpak_ref
            and u.name.startswith("python-")
        )
        if show_description and (u.category == "system" or python_in_development):
            info = self.pkg_info.get(u.name)
            if info and info.description:
                console.print(f"   {info.description}", style="dim", markup=False)
        if u.category == "system":
            return

        if (
            not u.flatpak_ref
            and (u.name, u.old_pkgver, u.new_pkgver) in self.gear_notes
        ):
            _print_gear_notes(u, self.gear_sections)
            return

        changelog = resolve_one_changelog(
            u,
            self.sources,
            self.cache,
            self.token,
            discovery_errors=self.discovery_errors,
            notes_cache=self.notes_cache,
        )
        parent = (
            shared_notes_parent(self.sources.get(u.name, ""))
            if not u.flatpak_ref
            else ""
        )
        if parent and u.change_type is ChangeType.VERSION:
            console.print(
                f"   Paquete vinculado a {display_name(parent, self.aliases)}.",
                style="dim",
                markup=False,
            )

        if changelog and (
            (changelog["type"] in {"text", "link"} and changelog.get("url"))
            or (
                changelog["type"] == "range"
                and changelog["target_found"]
                and any(entry.get("url") for entry in changelog["entries"])
            )
        ):
            already_shown = self.shown_notes[u.old_pkgver, u.new_pkgver]
            for notes, title in already_shown:
                if changelog == notes:
                    console.print(
                        f"   📝 Notas compartidas con {title}.",
                        style="dim",
                        markup=False,
                    )
                    return
            already_shown.append(
                (changelog, group_title or display_name(u.name, self.aliases))
            )

        _print_changelog(changelog, u, parent)

    def print_update(self, u: PackageUpdate) -> None:
        name = _update_name(u, self.aliases)
        if (
            u.flatpak_ref
            and u.flatpak_kind == "runtime"
            and (not u.new_pkgver or u.old_pkgver == u.new_pkgver)
        ):
            branch = u.flatpak_ref.rsplit("/", 1)[-1]
            kind = "extensión" if u.flatpak_extension else "runtime"
            console.print(f"🟡 {name} · {kind}, rama {branch}")
            console.print("   [dim]Sin notas verificadas para esta compilación.[/dim]")
            return
        if u.flatpak_ref and u.old_pkgver == u.new_pkgver:
            version = f" {u.new_pkgver}" if u.new_pkgver else ""
            console.print(f"🟡 {name}{version} (actualización del paquete)")
            return
        if u.change_type is ChangeType.VERSION:
            marker = BUMP_ICONS.get(u.version_bump, "🆕 " if u.is_new else "🟢 ")
            old = u.old_pkgver or "desconocida"
            new = u.new_pkgver or "desconocida"
            console.print(f"{marker}{name} {old} → {new}")
        else:
            version = (
                f" {u.new_pkgver}" if _related_key(u, u.name) in self.related else ""
            )
            console.print(f"🟡 {name}{version} (pkgrel {u.old_pkgrel}→{u.new_pkgrel})")
        _print_related(u, self.related, self.aliases)
        self._print_update_detail(u)

    def print_group(self, rel: dict) -> None:
        marker = BUMP_ICONS.get(rel["bump"], "🟢 ")
        title = GROUP_TITLES.get(rel["group"], rel["group"])
        console.print(
            f"{marker}{title} {rel['old']} → {rel['new']} ({rel['count']} paquetes)"
        )
        if members := rel.get("members"):
            console.print("   " + ", ".join(members), style="dim")
        description = GROUP_DESCRIPTIONS.get(rel["group"])
        if description:
            console.print(f"   {description}", style="dim", markup=False)
        template = GROUP_URLS.get(rel["group"])
        if template:
            version = rel["new"].split(":")[-1]
            major = version.split(".")[0]
            url = template.format(major=major, version=version)
            if rel["group"] == "kde-applications":
                changelog = KDE_GEAR_CHANGELOG.format(version=version)
                console.print(f"   [dim]Anuncio: {url}[/dim]")
                console.print(f"   [dim]Changelog completo: {changelog}[/dim]")
            else:
                console.print(f"   [dim]📝 Notas de versión: {url}[/dim]")
        elif rel["bump"] is VersionBump.SNAPSHOT:
            console.print("   [dim]Instantánea de desarrollo.[/dim]")
        elif representative := rel.get("representative"):
            self._print_update_detail(
                representative, show_description=description is None, group_title=title
            )

    def print_sections(
        self, individual: list[PackageUpdate], group_releases: list[dict]
    ) -> None:
        by_category = defaultdict(list)
        for update in individual:
            category = (
                "unclassified" if update.needs_classification else update.category
            )
            by_category[category].append(update)

        plasma = [rel for rel in group_releases if rel["group"] == "plasma"]
        other_groups = [rel for rel in group_releases if rel["group"] != "plasma"]
        for category, title in CATEGORY_TITLES.items():
            items = by_category.get(category, [])
            section_groups = plasma if category == "desktop" else []
            if not items and not section_groups:
                continue
            _print_header(title)
            for update in items:
                self.print_update(update)
            for rel in section_groups:
                _print_plasma(rel, self.aliases)

        if other_groups:
            _print_header("📦 Lanzamientos en bloque")
            for rel in other_groups:
                self.print_group(rel)

        if unclassified := by_category.get("unclassified"):
            _print_header("❓ Sin clasificar")
            for update in unclassified:
                self.print_update(update)
            console.print("[dim]Añádelos a packages.yaml para clasificarlos.[/dim]")


def render(
    updates: list[PackageUpdate],
    sources: dict[str, str],
    group_releases=None,
    absorbed=None,
    *,
    pkg_info=None,
    discovery_errors: dict[str, str] | None = None,
    notes_cache: ReleaseNotesCache | None = None,
    group_rebuilds: list[tuple[str, list[PackageUpdate]]] | None = None,
    package_bases: dict[str, str] | None = None,
    pending_summary: str = "",
) -> None:
    group_releases = group_releases or []
    absorbed = absorbed or set()
    group_rebuilds = group_rebuilds or []
    package_bases = package_bases or {}
    grouped_rebuilds = {
        member.name for _, members in group_rebuilds for member in members
    }
    if pkg_info is None:
        pkg_info = get_package_info()
    console.print(f"[bold]Actualizaciones pendientes: {len(updates)}[/bold]")
    if pending_summary:
        console.print(pending_summary, markup=False)

    grouped_names = grouped_rebuilds.union(absorbed)
    visible = [
        u
        for u in updates
        if u.visible and (u.flatpak_ref or u.name not in grouped_names)
    ]

    individual, related = _group_related(visible, sources, package_bases)

    report = _Report(
        sources, pkg_info, discovery_errors, notes_cache, group_releases, related
    )
    report.print_sections(individual, group_releases)
    _print_rebuilds(updates, group_rebuilds, grouped_rebuilds, report.aliases)
