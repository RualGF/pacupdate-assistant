import os
import subprocess
from dataclasses import dataclass, field
from email.parser import BytesHeaderParser
from pathlib import Path

import pypi
from models import PackageUpdate, UpdateCheckError


@dataclass
class PackageInfo:
    description: str = ""
    installed_from: str = ""
    base: str = ""
    required_by: list[str] = field(default_factory=list)
    url: str = ""
    version: str = ""


@dataclass(frozen=True)
class PythonDistribution:
    name: str
    source: str | None


def _read_distribution(path: Path) -> PythonDistribution | None:
    try:
        with path.open("rb") as stream:
            metadata = BytesHeaderParser().parsebytes(stream.read(256 * 1024))
    except OSError:
        return None
    name = str(metadata.get("Name", "")).strip()
    if not name or not all(c.isalnum() or c in "._-" for c in name):
        return None
    links = {"Homepage": str(metadata.get("Home-page", ""))}
    for item in metadata.get_all("Project-URL", []):
        key, _, link = str(item).partition(",")
        links[key.strip()] = link.strip()
    return PythonDistribution(name, pypi.project_source(links))


def get_python_distributions(packages: list[str]) -> dict[str, PythonDistribution]:
    """Lee solo los metadatos propiedad de cada paquete, incluso desde un venv."""
    if not packages:
        return {}
    result = _run_pacman(["pacman", "-Ql", "--", *packages])
    files = {}
    for line in result.stdout.splitlines():
        name, _, path = line.partition(" ")
        if name in packages and path.endswith(".dist-info/METADATA"):
            files.setdefault(name, []).append(Path(path))
    return {
        name: dist
        for name, paths in files.items()
        if len(paths) == 1 and (dist := _read_distribution(paths[0]))
    }


def get_package_info() -> dict[str, PackageInfo]:
    """Una sola llamada a pacman -Qi, captura todo lo que necesitamos de golpe."""
    result = _run_pacman(["pacman", "-Qi"])
    info = {}
    for block in result.stdout.split("\n\n"):
        fields = {}
        for line in block.splitlines():
            if line and not line[0].isspace():
                key, separator, value = line.partition(":")
                if separator:
                    fields[key.strip()] = value.strip()
        if name := fields.get("Name"):
            required_by = fields.get("Required By", "")
            info[name] = PackageInfo(
                description=fields.get("Description", ""),
                installed_from=fields.get("Installed From", ""),
                base=fields.get("Base") or name,
                required_by=[] if required_by == "None" else required_by.split(),
                url=fields.get("URL", ""),
                version=fields.get("Version", ""),
            )
    return info


def _run_pacman(
    args: list[str], *, timeout: int | None = None
) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    return subprocess.run(
        args, capture_output=True, text=True, check=False, env=env, timeout=timeout
    )


def run_checkupdates() -> list[str]:
    try:
        result = _run_pacman(["checkupdates", "--nocolor"], timeout=60)
    except FileNotFoundError as error:
        raise UpdateCheckError(
            "No se encontró checkupdates. Instala pacman-contrib."
        ) from error
    except subprocess.TimeoutExpired as error:
        raise UpdateCheckError("checkupdates tardó más de 60 segundos.") from error
    except OSError as error:
        raise UpdateCheckError(f"No se pudo ejecutar checkupdates. {error}") from error

    if result.returncode == 2:
        return []
    if result.returncode != 0:
        detail = (
            result.stderr.strip()
            or f"checkupdates terminó con código {result.returncode}."
        )
        raise UpdateCheckError(detail)
    return [line for line in result.stdout.splitlines() if line.strip()]


def _split_version(version: str) -> tuple[str, str]:
    # "2:1.2.3-4" -> pkgver="2:1.2.3", pkgrel="4"
    pkgver, _, pkgrel = version.rpartition("-")
    return pkgver, pkgrel


def package_update(name: str, old: str, new: str) -> PackageUpdate:
    old_pkgver, old_pkgrel = _split_version(old)
    new_pkgver, new_pkgrel = _split_version(new)
    return PackageUpdate(name, old_pkgver, old_pkgrel, new_pkgver, new_pkgrel)


def parse_checkupdates(lines: list[str]) -> list[PackageUpdate]:
    updates = []
    for line in lines:
        fields = line.split()
        if len(fields) == 4 and fields[2] == "->":
            updates.append(package_update(fields[0], fields[1], fields[3]))
    return updates


def get_foreign_packages() -> set[str]:
    result = _run_pacman(["pacman", "-Qmq"])
    return set(result.stdout.split())


def get_foreign_package_versions() -> dict[str, str]:
    try:
        result = _run_pacman(["pacman", "-Qm"], timeout=10)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise UpdateCheckError(
            f"No se pudieron consultar los paquetes foráneos. {error}"
        ) from error

    if result.returncode == 1 and not (result.stdout.strip() or result.stderr.strip()):
        return {}
    if result.returncode != 0 or result.stderr.strip():
        detail = (
            result.stderr.strip()
            or f"pacman -Qm terminó con código {result.returncode}."
        )
        raise UpdateCheckError(detail)

    installed = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 2:
            raise UpdateCheckError("pacman -Qm devolvió un listado inesperado.")
        name, version = fields
        installed[name] = version
    return installed


def compare_versions(first: str, second: str) -> int:
    try:
        result = _run_pacman(["vercmp", first, second], timeout=5)
        if result.returncode != 0:
            raise UpdateCheckError("vercmp no pudo comparar las versiones de AUR.")
        return int(result.stdout.strip())
    except (OSError, subprocess.TimeoutExpired, ValueError) as error:
        raise UpdateCheckError(
            f"No se pudo comparar la versión de AUR con vercmp. {error}"
        ) from error


def get_installed_version(pkgname: str) -> str | None:
    result = _run_pacman(["pacman", "-Q", pkgname])
    if result.returncode != 0:
        return None
    parts = result.stdout.strip().split()
    return parts[1] if len(parts) == 2 else None


def get_package_groups(allowed: set[str] | None = None) -> dict[str, str]:
    """Selecciona el primer grupo admitido de cada paquete instalado."""
    result = _run_pacman(["pacman", "-Qg"])
    groups: dict[str, str] = {}
    for line in result.stdout.splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) == 2:
            group, name = parts
            if allowed is None or group in allowed:
                groups.setdefault(name, group)
    return groups


def get_package_bases(updates: list[PackageUpdate]) -> dict[str, str]:
    native = [update for update in updates if not update.flatpak_ref]
    if not native:
        return {}
    try:
        result = _run_pacman(["pacman-conf", "DBPath"])
    except FileNotFoundError:
        return {}
    if result.returncode != 0 or not result.stdout.strip():
        return {}

    database = Path(result.stdout.strip()) / "local"
    bases = {}
    for update in native:
        versions = dict.fromkeys(
            (update.old_version, update.old_version.split(":", 1)[-1])
        )
        for version in versions:
            desc = database / f"{update.name}-{version}" / "desc"
            try:
                fields = desc.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeError):
                continue
            if "%BASE%" in fields:
                index = fields.index("%BASE%") + 1
                if (
                    index < len(fields)
                    and fields[index]
                    and not fields[index].startswith("%")
                ):
                    bases[update.name] = fields[index]
            break
    return bases
