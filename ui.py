import re
from collections import defaultdict

from rich.console import Console
from rich.emoji import Emoji
from rich.markdown import Markdown
from rich.text import Text

from cache import ReleaseNotesCache, load_github_repo_cache
from config import load_aliases, load_descriptions, load_github_token, load_packages_map
from models import ChangeType, PackageUpdate, VersionBump
from pacman import get_package_info
from release_notes import (
    COMPONENT_PAGES,
    NotesLookupError,
    component_anchors,
    component_page,
    component_sections,
)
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


def _print_version_notes(notes: dict, version: str, urls: set[str]) -> None:
    url = notes["url"]
    label = f"Notas de la versión {version}"
    body = notes.get("body") or ""
    if re.fullmatch(
        r"https://www\.nvidia\.com/[\w-]+/drivers/details/\d+/?", body.strip()
    ):
        console.print(
            f"   📝 Ficha del controlador {version}: {body.strip()}",
            style="dim",
            markup=False,
        )
        return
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
        if general_url := changelog.get("general_url"):
            console.print(
                f"   📝 Changelog general: {general_url}",
                style="dim",
                markup=False,
                soft_wrap=True,
            )
        if changelog.get("url"):
            console.print(f"   [dim]Referencia de la versión: {changelog['url']}[/dim]")


def _related_key(u: PackageUpdate, name: str) -> tuple[str, ...]:
    if u.change_type is ChangeType.REBUILD:
        return name, u.category, u.old_version, u.new_version
    return name, u.category, u.old_pkgver, u.new_pkgver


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
        if u.name.startswith("lib32-"):
            # La pareja multilib ya se comprobó al agrupar las bases.
            parent = ""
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


def _group_category(rel: dict, categories: dict[str, str]) -> str:
    """Respeta la categoría del paquete base aunque solo se actualicen sus hijos."""
    group = rel["group"]
    if group in categories:
        return categories[group]
    representative = rel.get("representative")
    if representative and (representative.known or representative.category != "system"):
        return representative.category
    member_categories = {
        categories[name] for name in rel.get("members", []) if name in categories
    }
    if len(member_categories) == 1:
        return member_categories.pop()
    return "system"


def _print_component_links(group, names, page, sections, aliases):
    links = Text("   Apartados: ", style="dim")
    count = 0
    for name in names:
        for index, anchor in enumerate(component_anchors(group, name, sections)):
            if count:
                links.append(", " if not index else " / ")
            label = str(index + 1) if index else display_name(name, aliases)
            links.append(label, style=f"underline link {page}#{anchor}")
            count += 1
    if count:
        console.print(links)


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
            title = display_name(group, aliases)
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
        self.descriptions = load_descriptions()
        self.shown_notes: dict[tuple[str, str], list[tuple[dict, str]]] = defaultdict(
            list
        )
        self.group_pages = {
            component_page(rel["group"], rel["old"], rel["new"])
            for rel in group_releases
            if rel["group"] in COMPONENT_PAGES
        }
        self.sections: dict[str, dict[str, list[str]]] = {}

    def _sections(self, group, url):
        if url not in self.sections:
            try:
                title = display_name(group, self.aliases)
                self.sections[url] = component_sections(group, url, title)
            except NotesLookupError:
                self.sections[url] = {}
        return self.sections[url]

    def _component_name(self, group, name):
        info = self.pkg_info.get(name)
        if group == "qt6" and info and info.base:
            return info.base
        return name

    def _print_component(self, u: PackageUpdate):
        group = u.notes_group
        page = component_page(group, u.old_pkgver, u.new_pkgver)
        sections = self._sections(group, page)
        component = self._component_name(group, u.name)
        anchors = component_anchors(group, component, sections)
        title = display_name(group, self.aliases)
        if anchors:
            for anchor in anchors:
                console.print(
                    f"   📝 Cambios de {component}: {page}#{anchor}",
                    style="dim",
                    markup=False,
                    soft_wrap=True,
                )
        elif page in self.group_pages:
            label = "Changelog completo" if sections else "Referencia general"
            console.print(f"   📝 {label} en {title}.", style="dim", markup=False)
        else:
            source = self.sources.get(u.name, "")
            url = source.removeprefix("link:") if source.startswith("link:") else page
            console.print(
                f"   Sin apartado verificado. Referencia general: {url}",
                style="dim",
                markup=False,
                soft_wrap=True,
            )

    def _print_family(self, rel):
        group = rel["group"]
        version = rel["new"].split(":")[-1]
        page = component_page(group, rel["old"], version)
        sections = self._sections(group, page)
        if group == "plasma":
            major = version.split(".")[0]
            announcement = f"https://kde.org/es/announcements/plasma/{major}/{version}/"
        elif group == "kde-applications":
            announcement = f"https://kde.org/es/announcements/gear/{version}/"
        else:
            announcement = ""
        if announcement:
            console.print(f"   Anuncio: {announcement}", style="dim", markup=False)
        label = "Changelog completo" if sections else "Referencia general sin verificar"
        console.print(f"   {label}: {page}", style="dim", markup=False, soft_wrap=True)
        components = dict.fromkeys(
            self._component_name(group, name) for name in rel.get("components", [])
        )
        _print_component_links(group, components, page, sections, self.aliases)

    def _print_update_detail(
        self, u: PackageUpdate, *, show_description: bool = True, group_title: str = ""
    ) -> None:
        python_in_development = (
            u.category == "development"
            and not u.flatpak_ref
            and u.name.startswith("python-")
        )
        if show_description:
            description = self.descriptions.get(u.name)
            info = self.pkg_info.get(u.name)
            if (
                not description
                and info
                and (u.category == "system" or python_in_development or u.family)
            ):
                description = info.description
            if description:
                console.print(f"   {description}", style="dim", markup=False)
        if (
            u.notes_group
            and u.category != "system"
            and u.change_type is ChangeType.VERSION
        ):
            self._print_component(u)
            return
        if u.category == "system" or u.family:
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
        group = rel["group"]
        title = (
            "Paquetes de Plasma"
            if group == "plasma"
            else display_name(group, self.aliases)
        )
        console.print(
            f"{marker}{title} {rel['old']} → {rel['new']} ({rel['count']} paquetes)"
        )
        if highlighted := rel.get("highlighted"):
            names = ", ".join(display_name(name, self.aliases) for name in highlighted)
            console.print(f"   Incluye: {names}", style="dim", markup=False)
        if members := rel.get("members"):
            console.print("   " + ", ".join(members), style="dim")
        description = self.descriptions.get(group)
        if description:
            console.print(f"   {description}", style="dim", markup=False)
        if group in COMPONENT_PAGES:
            self._print_family(rel)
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

        groups_by_category = defaultdict(list)
        categories = load_packages_map()
        for release in group_releases:
            category = _group_category(release, categories)
            groups_by_category[category].append(release)

        for category, title in CATEGORY_TITLES.items():
            items = by_category.get(category, [])
            section_groups = groups_by_category.get(category, [])
            if not items and not section_groups:
                continue
            _print_header(title)
            for update in items:
                self.print_update(update)
            for rel in section_groups:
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
