from dotenv import load_dotenv

from cache import ReleaseNotesCache, load_seen_packages, save_seen_packages
from config import load_group_names, load_packages_sources
from flatpak import get_flatpak_updates
from models import PackageUpdate, UpdateCheckError
from pacman import get_package_bases, get_package_groups, get_package_info
from ui import render
from updater import (
    classify_updates,
    detect_group_rebuilds,
    detect_group_releases,
    get_aur_updates,
    get_updates,
    resolve_github_repos,
    summarize_pending_changes,
)


def _collect_updates(
    sources: dict[str, str],
) -> tuple[list[PackageUpdate], set[str], list[str]]:
    issues = []
    updates = []
    foreign = set()
    for source, check in (("pacman", get_updates), ("AUR", get_aur_updates)):
        try:
            batch = check()
            updates.extend(batch)
            if source == "AUR":
                foreign = {update.name for update in batch}
        except UpdateCheckError as error:
            issues.append(f"⚠ No se pudo completar la consulta de {source}. {error}")

    flatpaks, flatpak_failed = get_flatpak_updates(sources)
    updates.extend(flatpaks)
    if flatpak_failed:
        issues.append("⚠ No se pudo completar la consulta de Flatpak.")
    return updates, foreign, issues


def main() -> int:
    load_dotenv()
    sources = load_packages_sources()
    updates, foreign, issues = _collect_updates(sources)
    for issue in issues:
        print(issue)

    pending_summary = "" if issues else summarize_pending_changes(updates)
    if not updates:
        if issues:
            print("No se pudo confirmar si hay actualizaciones pendientes.")
            return 1
        print("✅ Sistema actualizado, no hay paquetes pendientes.")
        if pending_summary:
            print(pending_summary)
        return 0

    if issues:
        print("Mostrando las actualizaciones que se pudieron comprobar.")

    native = any(not update.flatpak_ref for update in updates)
    bases = get_package_bases(updates) if native else {}
    groups = get_package_groups(load_group_names()) if native else {}
    seen = load_seen_packages()
    classify_updates(updates, seen, bases=bases, groups=groups)
    save_seen_packages(seen | {u.name for u in updates})

    pkg_info = {}
    discovery_errors = {}
    group_releases, absorbed = [], set()
    group_rebuilds = []
    if native:
        pkg_info = get_package_info()
        for name, base in bases.items():
            if name in pkg_info:
                pkg_info[name].base = base
        group_releases, absorbed = detect_group_releases(
            updates, groups, bases, sources, pkg_info=pkg_info
        )
        group_rebuilds = detect_group_rebuilds(updates, groups, bases)
        representatives = {
            release["representative"].name
            for release in group_releases
            if "representative" in release
        }
        candidates = [
            update
            for update in updates
            if update.category != "system"
            and not update.family
            and not update.notes_group
            and (update.name not in absorbed or update.name in representatives)
        ]
        discovery_errors = resolve_github_repos(
            candidates, pkg_info, sources, foreign=foreign
        )

    render(
        updates,
        sources,
        group_releases,
        absorbed,
        pkg_info=pkg_info,
        discovery_errors=discovery_errors,
        notes_cache=ReleaseNotesCache(),
        group_rebuilds=group_rebuilds,
        package_bases=bases,
        pending_summary=pending_summary,
    )
    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
