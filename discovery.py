"""Contrasta la identidad de un proyecto antes de consultar sus publicaciones."""

import time

import github
import gitlab
import pypi
from pacman import PackageInfo, PythonDistribution

REPO_TTL = 90 * 24 * 60 * 60


def fresh(entry: dict, version: str) -> bool:
    checked = entry.get("checked_at")
    if (
        not isinstance(checked, (int, float))
        or not 0 <= time.time() - checked < REPO_TTL
    ):
        return False
    return bool(entry.get("lookup_completed")) and (
        (entry.get("confidence") == "high" and entry.get("origin") != "PyPI")
        or entry.get("version") == version
    )


def identity(info: PackageInfo, dist: PythonDistribution | None) -> list:
    return [info.base, info.url, dist.name if dist else "", dist.source if dist else ""]


def _result(source: str | None, origin: str, issue: str = "") -> dict:
    kind, _, repo = (source or "").partition(":")
    return {
        "repo": repo or None,
        "host": kind,
        "origin": origin,
        "confidence": "high" if repo and not issue else "low",
        "issue": issue,
    }


def _inspect(source: str, origin: str, token: str | None) -> dict:
    host, _, repo = source.partition(":")
    details = (
        gitlab.repository_details(repo)
        if host == "gitlab"
        else github.repository_details(repo, token)
    )
    if not details:
        return _result(source, origin, f"No se ha encontrado el repositorio {repo}.")
    current = details["full_name"]
    if details["archived"] or details.get("disabled"):
        return _result(
            source, origin, f"Repositorio archivado o desactivado ({current})."
        )
    result = _result(f"{host}:{current}", origin)
    if current.casefold() != repo.casefold():
        result["redirected_from"] = repo
    return result


def declared_source(
    info: PackageInfo, dist: PythonDistribution | None, token: str | None
) -> dict | None:
    primary = pypi.repository_source(info.url)
    secondary = dist.source if dist else None
    if not primary:
        return _inspect(secondary, "METADATA", token) if secondary else None

    result = _inspect(primary, "pacman", token)
    if not secondary or primary.casefold() == secondary.casefold() or result["issue"]:
        return result
    # Los dos nombres pueden ser alias del mismo repositorio tras un traslado.
    if f"{result['host']}:{result['repo']}".casefold() == secondary.casefold():
        return result
    other = _inspect(secondary, "METADATA", token)
    if other["issue"] or (result["host"], result["repo"].casefold()) != (
        other["host"],
        other["repo"].casefold(),
    ):
        return _result(
            primary,
            "pacman",
            "Pacman y los metadatos de Python indican proyectos distintos "
            f"({primary}, {secondary}).",
        )
    return result


def pypi_source(
    dist: PythonDistribution, version: str, token: str | None
) -> dict | None:
    release = pypi.find_release(dist.name, version.split(":")[-1])
    if not release:
        return None
    url, source = release
    result = _inspect(source, "PyPI", token) if source else _result(None, "PyPI")
    result["release_url"] = url
    return result


def check_build_source(repo: str, name: str, installed: str, token: str | None) -> dict:
    result = _inspect(f"github:{repo}", "PKGBUILD", token)
    if result["issue"]:
        return result
    checks = github.verify_repo(result["repo"], name, installed, token)
    result["confidence"] = checks["confidence"]
    if not github.is_trustworthy(checks["confidence"]):
        result["issue"] = f"Repositorio sin corroborar ({repo})."
    return result
