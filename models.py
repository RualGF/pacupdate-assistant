import re
from dataclasses import dataclass
from datetime import date
from enum import Enum


class UpdateCheckError(RuntimeError):
    """La consulta de una fuente de actualizaciones quedó incompleta."""


class ChangeType(Enum):
    VERSION = "version"  # pkgver cambió → actualización real
    REBUILD = "rebuild"  # solo pkgrel cambió


class VersionBump(Enum):
    MAJOR = "major"
    MINOR = "minor"
    PATCH = "patch"
    CALENDAR = "calendar"
    SNAPSHOT = (
        "snapshot"  # paquete -git/-svn/-bzr, versión no comparable de forma fiable
    )
    UNKNOWN = "unknown"


_VCS_SUFFIXES = ("-git", "-svn", "-bzr", "-hg", "-cvs")
GIT_SNAPSHOT_RE = re.compile(r"\+r\d+\+g[0-9a-f]+")
_DATED_GIT_VERSION_RE = re.compile(r"(?:[0-9]+:)?[0-9]{8}\.[0-9]{6}\.g([0-9a-f]{7,40})")
_CALENDAR_VERSION_RE = re.compile(r"[0-9]{8}|[0-9]{4}([.-])[0-9]{2}\1[0-9]{2}")


def dated_git_revision(version: str) -> str | None:
    match = _DATED_GIT_VERSION_RE.fullmatch(version)
    return match[1] if match else None


def _numeric_parts(version: str) -> tuple[int, ...]:
    version = version.split(":")[-1]  # quita epoch (ej. "2:1.2.3" -> "1.2.3")
    return tuple(int(n) for n in re.findall(r"\d+", version))


def _is_calendar_version(version: str) -> bool:
    version = version.split(":")[-1]
    if not _CALENDAR_VERSION_RE.fullmatch(version):
        return False
    digits = version.replace(".", "").replace("-", "")
    try:
        date.fromisoformat(f"{digits[:4]}-{digits[4:6]}-{digits[6:]}")
    except ValueError:
        return False
    return True


def classify_bump(name: str, old_pkgver: str, new_pkgver: str) -> VersionBump:
    if (
        name.endswith(_VCS_SUFFIXES)
        or GIT_SNAPSHOT_RE.search(new_pkgver)
        or dated_git_revision(new_pkgver)
    ):
        return VersionBump.SNAPSHOT
    if _is_calendar_version(old_pkgver) and _is_calendar_version(new_pkgver):
        return VersionBump.CALENDAR

    old_parts = _numeric_parts(old_pkgver)
    new_parts = _numeric_parts(new_pkgver)
    if not old_parts or not new_parts:
        return VersionBump.UNKNOWN

    for i in range(min(len(old_parts), len(new_parts))):
        if old_parts[i] != new_parts[i]:
            if i == 0:
                return VersionBump.MAJOR
            if i == 1:
                return VersionBump.MINOR
            return VersionBump.PATCH
    return VersionBump.PATCH  # ej. añadió un componente nuevo (1.2 -> 1.2.1)


@dataclass
class PackageUpdate:
    name: str
    old_pkgver: str
    old_pkgrel: str
    new_pkgver: str
    new_pkgrel: str
    category: str = "system"
    known: bool = False  # Tiene una entrada individual en packages.yaml.
    is_new: bool = False  # ¿nunca visto antes en cache?
    flatpak_ref: str = ""
    flatpak_installation: str = ""
    flatpak_origin: str = ""
    flatpak_kind: str = "app"
    flatpak_name: str = ""
    flatpak_extension: bool = False
    family: str = ""  # Base o grupo del que hereda la categoría.
    notes_group: str = ""  # Índice de notas del componente en KDE o Qt.

    @property
    def change_type(self) -> ChangeType:
        return (
            ChangeType.VERSION
            if self.old_pkgver != self.new_pkgver
            else ChangeType.REBUILD
        )

    @property
    def old_version(self) -> str:
        return f"{self.old_pkgver}-{self.old_pkgrel}"

    @property
    def new_version(self) -> str:
        return f"{self.new_pkgver}-{self.new_pkgrel}"

    @property
    def visible(self) -> bool:
        """¿Se debe mostrar en el resumen, o es ruido?"""
        if self.flatpak_ref or self.change_type is ChangeType.VERSION:
            return True

        return self.known or self.is_new

    @property
    def version_bump(self) -> VersionBump:
        if self.change_type is not ChangeType.VERSION:
            return VersionBump.UNKNOWN
        return classify_bump(self.name, self.old_pkgver, self.new_pkgver)

    @property
    def needs_classification(self) -> bool:
        """Cambio real de versión, desconocido, Y la primera vez que lo vemos."""
        return (
            not self.flatpak_ref
            and not self.known
            and not self.family
            and self.is_new
            and self.change_type is ChangeType.VERSION
        )
