import os
from functools import lru_cache
from pathlib import Path

import yaml

DATA_DIR = Path(__file__).parent / "data"


def load_github_token() -> str | None:
    return os.environ.get("GITHUB_TOKEN")


@lru_cache(maxsize=1)
def _read_packages(path: Path, _modified_ns: int) -> dict[str, tuple[str, dict]]:
    """Indexa el YAML una vez y renueva el índice si se edita el archivo."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    packages = {}
    for category, entries in raw.items():
        section = "development" if category == "python" else category
        for name, metadata in (entries or {}).items():
            packages[name] = (section, metadata if isinstance(metadata, dict) else {})
    return packages


def _packages() -> dict[str, tuple[str, dict]]:
    path = DATA_DIR / "packages.yaml"
    return _read_packages(path, path.stat().st_mtime_ns)


def load_packages_map() -> dict[str, str]:
    return {name: category for name, (category, _) in _packages().items()}


def load_group_names() -> set[str]:
    return {
        name
        for name, (_, metadata) in _packages().items()
        if metadata.get("group") is True
    }


def load_descriptions() -> dict[str, str]:
    return {
        name: metadata["description"]
        for name, (_, metadata) in _packages().items()
        if metadata.get("description")
    }


def load_packages_sources() -> dict[str, str]:
    return {
        name: metadata["source"]
        for name, (_, metadata) in _packages().items()
        if metadata.get("source")
    }


def load_aliases() -> dict[str, str]:
    path = DATA_DIR / "aliases.yaml"
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def load_release_notes_settings(name: str) -> dict[str, str]:
    _, metadata = _packages().get(name, ("", {}))
    settings = metadata.get("release_notes")
    return settings.copy() if isinstance(settings, dict) else {}
