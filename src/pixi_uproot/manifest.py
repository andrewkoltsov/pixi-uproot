"""Manifest reading: declarations, features, environments."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from .model import Declaration, Diagnostic

CONDA_TABLES = ("dependencies", "host-dependencies", "build-dependencies")
PYPI_TABLE = "pypi-dependencies"
DEP_TABLES = (*CONDA_TABLES, PYPI_TABLE)

DEFAULT = "default"


@dataclass
class Manifest:
    path: Path
    declarations: list[Declaration] = field(default_factory=list)
    # environment name -> features it uses, in order
    environments: dict[str, list[str]] = field(default_factory=dict)
    diagnostics: list[Diagnostic] = field(default_factory=list)


def find_manifest(start: Path) -> Path | None:
    """Search upward from start: pixi.toml first, then pyproject.toml with [tool.pixi]."""
    for d in [start, *start.parents]:
        p = d / "pixi.toml"
        if p.is_file():
            return p
        p = d / "pyproject.toml"
        if p.is_file() and _has_tool_pixi(p):
            return p
    return None


def _has_tool_pixi(path: Path) -> bool:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False
    return "pixi" in data.get("tool", {})


def selector_matches(selector: str, platform: str) -> bool | None:
    """Whether a target selector applies to a platform. None for unknown selectors."""
    if selector == platform:
        return True
    os_part = platform.split("-", 1)[0]
    if selector in ("linux", "osx", "win", "emscripten", "wasi"):
        return os_part == selector
    if selector == "unix":
        return os_part in ("linux", "osx")
    if "-" in selector:  # another concrete platform
        return False
    return None


def load_manifest(path: Path) -> Manifest:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    m = Manifest(path=path)
    if path.name == "pyproject.toml":
        pixi = data.get("tool", {}).get("pixi", {})
        prefix = "tool.pixi."
        _read_pyproject_standard(data, m)
    else:
        pixi = data
        prefix = ""

    _read_feature(pixi, DEFAULT, prefix, m)
    for fname, ftable in pixi.get("feature", {}).items():
        _read_feature(ftable, fname, f"{prefix}feature.{fname}.", m)

    if "package" in pixi and any(k.endswith("dependencies") for k in pixi["package"]):
        m.diagnostics.append(
            Diagnostic(
                "unsupported_manifest_construct",
                "dependencies of [package] (pixi build) are not analyzed",
                f"{prefix}package",
            )
        )

    m.environments = _read_environments(pixi.get("environments"), prefix, m)
    return m


def _read_feature(table: dict, feature: str, prefix: str, m: Manifest) -> None:
    _read_dep_tables(table, feature, None, prefix, m)
    for sel, ttable in table.get("target", {}).items():
        _read_dep_tables(ttable, feature, sel, f"{prefix}target.{sel}.", m)


def _read_dep_tables(table: dict, feature: str, selector: str | None, prefix: str, m: Manifest) -> None:
    for tname in DEP_TABLES:
        deps = table.get(tname)
        if not isinstance(deps, dict):
            continue
        kind = "pypi" if tname == PYPI_TABLE else "conda"
        for raw in deps:
            name = canonicalize_name(raw) if kind == "pypi" else raw.lower()
            m.declarations.append(Declaration(kind, name, feature, tname, selector, f"{prefix}{tname}.{raw}"))


def _read_pyproject_standard(data: dict, m: Manifest) -> None:
    project = data.get("project", {})
    for i, spec in enumerate(project.get("dependencies", [])):
        _add_pep508(spec, DEFAULT, "project.dependencies", f"project.dependencies[{i}]", m)
    for group, specs in project.get("optional-dependencies", {}).items():
        for i, spec in enumerate(specs):
            _add_pep508(
                spec,
                group,
                "project.optional-dependencies",
                f"project.optional-dependencies.{group}[{i}]",
                m,
            )
    for group, specs in data.get("dependency-groups", {}).items():
        for i, spec in enumerate(specs):
            if isinstance(spec, str):
                _add_pep508(spec, group, "dependency-groups", f"dependency-groups.{group}[{i}]", m)


def _add_pep508(spec: str, feature: str, table: str, toml_path: str, m: Manifest) -> None:
    try:
        req = Requirement(spec)
    except InvalidRequirement:
        m.diagnostics.append(
            Diagnostic("unsupported_manifest_construct", f"cannot parse requirement {spec!r}", toml_path)
        )
        return
    m.declarations.append(Declaration("pypi", canonicalize_name(req.name), feature, table, None, toml_path))


def _read_environments(envs: object, prefix: str, m: Manifest) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    if isinstance(envs, dict):
        for name, value in envs.items():
            if isinstance(value, list):
                features, no_default = list(value), False
            elif isinstance(value, dict):
                features = list(value.get("features", []))
                no_default = bool(value.get("no-default-feature", False))
            else:
                m.diagnostics.append(
                    Diagnostic(
                        "unsupported_manifest_construct",
                        "unknown environment format",
                        f"{prefix}environments.{name}",
                    )
                )
                continue
            result[name] = features if no_default else [*features, DEFAULT]
    result.setdefault(DEFAULT, [DEFAULT])
    return result


def active_declarations(
    m: Manifest, environment: str, platform: str
) -> tuple[list[Declaration], list[Diagnostic]]:
    """Declarations active in an environment x platform pair."""
    features = set(m.environments.get(environment, []))
    out: list[Declaration] = []
    diags: list[Diagnostic] = []
    for d in m.declarations:
        if d.feature not in features:
            continue
        if d.target_selector is not None:
            match = selector_matches(d.target_selector, platform)
            if match is None:
                diags.append(
                    Diagnostic(
                        "unsupported_manifest_construct",
                        f"unknown target selector {d.target_selector!r}",
                        d.toml_path,
                    )
                )
                continue
            if not match:
                continue
        out.append(d)
    return out, diags
