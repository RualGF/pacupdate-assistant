"""Revisa las fuentes automáticas de los paquetes instalados sin cambiar la caché."""

import argparse
from collections import defaultdict

from dotenv import load_dotenv
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn

import config
import pacman
from cache import load_github_repo_cache
from models import VersionBump, classify_bump
from release_notes import COMPONENT_PAGES, NotesLookupError
from updater import discover_source


def audit_issue(previous: dict, result: dict) -> str:
    if message := result.get("issue"):
        return message
    repo = result.get("repo")
    old = previous.get("repo") or result.get("redirected_from")
    if not repo:
        if result.get("release_url"):
            return "PyPI confirma la versión, pero no indica un repositorio."
        return "No se pudo confirmar el repositorio del proyecto."
    if old and old.casefold() != repo.casefold():
        origins = {
            "pacman": "web declarada en pacman",
            "METADATA": "metadatos de Python",
            "PKGBUILD": "receta del paquete",
        }
        origin = result["origin"]
        return f"{old} → {repo} ({origins.get(origin, origin)})"
    return ""


def print_report(total, sections):
    titles = {
        "changed": "🔄 Cambios detectados · No requieren intervención",
        "review": "🔎 Por revisar · Puedes indicar source en data/packages.yaml",
        "publication": "📦 Publicaciones sin enlace a las notas",
        "error": "⚠ Consultas incompletas · Vuelve a intentarlo más tarde",
    }
    clean = total - sum(len(items) for items in sections.values())
    print(
        f"Paquetes revisados: {total} · Sin incidencias: {clean} · "
        f"Consultas incompletas: {len(sections.get('error', []))}"
    )
    for key, title in titles.items():
        if items := sections.get(key):
            print(f"\n{title} ({len(items)})")
            for item in items:
                print(f"  {item}")
    if sections.get("changed"):
        print(
            "\nLa auditoría solo compara. main.py renovará cada fuente cuando "
            "el paquete tenga una actualización que requiera notas."
        )


def audit_targets(installed, names):
    sources = config.load_packages_sources()
    groups = pacman.get_package_groups(config.load_group_names())
    categories = config.load_packages_map()
    automatic = {
        name
        for name, category in categories.items()
        if category != "system" and name not in config.load_group_names()
    }
    selected = set(names) if names else automatic.intersection(installed)
    updates = []
    for name in sorted(selected):
        if name not in installed:
            print(f"⚠ {name} · No está instalado mediante pacman.")
            continue
        if name in sources or groups.get(name) in COMPONENT_PAGES:
            if names:
                print(f"· {name} · Tiene fuente configurada o notas de grupo.")
            continue
        version = installed[name].version
        update = pacman.package_update(name, version, version)
        if classify_bump(name, "0", update.new_pkgver) is VersionBump.SNAPSHOT:
            if names:
                print(f"· {name} · Instantánea de desarrollo.")
            continue
        updates.append(update)
    return updates


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "paquetes", nargs="*", help="Limita la revisión a estos paquetes."
    )
    args = parser.parse_args()
    load_dotenv()
    console = Console(stderr=True)
    with Progress(
        SpinnerColumn(),
        TextColumn("{task.description}", markup=False),
        TimeElapsedColumn(),
        console=console,
        transient=True,
        disable=not console.is_terminal,
    ) as progress:
        task = progress.add_task("Consultando pacman…", total=None)
        report = audit(args.paquetes, progress, task)
    if report is None:
        return 1
    total, sections = report
    print_report(total, sections)
    return int(bool(sections.get("error")))


def audit(names, progress, task):
    installed = pacman.get_package_info()
    if not installed:
        print("No se pudo consultar el inventario de pacman.")
        return None
    updates = audit_targets(installed, names)
    progress.update(task, description="Leyendo metadatos…", refresh=True)
    bases = pacman.get_package_bases(updates)
    distributions = pacman.get_python_distributions(
        [u.name for u in updates if u.name.startswith("python-")]
    )
    cache = load_github_repo_cache()
    token = config.load_github_token()
    foreign = pacman.get_foreign_packages()
    sections = defaultdict(list)
    for number, u in enumerate(updates, 1):
        progress.update(
            task,
            description=f"Revisando {number}/{len(updates)} · {u.name}",
            refresh=True,
        )
        info = installed[u.name]
        info.base = bases.get(u.name, info.base)
        try:
            result = discover_source(
                u, info, distributions.get(u.name), u.name in foreign, token
            )
            message = audit_issue(cache.get(u.name, {}), result)
        except NotesLookupError as error:
            sections["error"].append(f"{u.name} · {error}")
            continue
        if not message:
            continue
        if result.get("issue"):
            key = "review"
        elif result.get("repo"):
            key = "changed"
        elif result.get("release_url"):
            key = "publication"
        else:
            key = "review"
        sections[key].append(f"{u.name} · {message}")
    return len(updates), sections


if __name__ == "__main__":
    raise SystemExit(main())
