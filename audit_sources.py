"""Revisa las fuentes automáticas de los paquetes instalados sin cambiar la caché."""

import argparse

from dotenv import load_dotenv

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
            return "Versión en PyPI sin repositorio identificado."
        return "Sin repositorio corroborado."
    if old and old.casefold() != repo.casefold():
        return f"{old} → {repo} ({result['origin']})"
    return ""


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
    installed = pacman.get_package_info()
    if not installed:
        print("No se pudo consultar el inventario de pacman.")
        return 1
    updates = audit_targets(installed, args.paquetes)
    bases = pacman.get_package_bases(updates)
    distributions = pacman.get_python_distributions(
        [u.name for u in updates if u.name.startswith("python-")]
    )
    cache = load_github_repo_cache()
    token = config.load_github_token()
    foreign = pacman.get_foreign_packages()
    issues = errors = 0
    for u in updates:
        info = installed[u.name]
        info.base = bases.get(u.name, info.base)
        try:
            result = discover_source(
                u, info, distributions.get(u.name), u.name in foreign, token
            )
            message = audit_issue(cache.get(u.name, {}), result)
        except NotesLookupError as error:
            errors += 1
            print(f"⚠ {u.name} · Consulta incompleta. {error}", flush=True)
            continue
        if message:
            issues += 1
            print(f"↳ {u.name} · {message}", flush=True)
    print(
        f"Paquetes revisados: {len(updates)} · Avisos: {issues} "
        f"· Consultas incompletas: {errors}"
    )
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
