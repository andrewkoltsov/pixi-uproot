"""Manifest reading: declarations, features, environments."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import tomli as tomllib  # TOML 1.1: pixi manifests use multi-line inline tables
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
    # dependencies of [package] (pixi build); active where a [dev] table points at this package
    package_declarations: list[Declaration] = field(default_factory=list)
    # environments defined only by inline dependency tables: pixi drops the environment from the
    # manifest when the last of them is removed
    inline_only_environments: set[str] = field(default_factory=set)
    # named features with more than dependency tables (tasks, channels, [dev], ...): they survive
    # the removal of all their dependencies
    features_with_settings: set[str] = field(default_factory=set)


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
    """Whether a target selector or an `if(...)` condition applies to a platform. None if unknown."""
    if selector.startswith("if(") and selector.endswith(")"):
        selector = selector[3:-1].strip()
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

    if isinstance(pixi.get("package"), dict):
        _read_package(pixi["package"], f"{prefix}package.", m)
    _read_feature(pixi, DEFAULT, prefix, m)
    for fname, ftable in pixi.get("feature", {}).items():
        _read_feature(ftable, fname, f"{prefix}feature.{fname}.", m)
        if isinstance(ftable, dict) and not _only_dependencies(ftable):
            m.features_with_settings.add(fname)

    m.environments = _read_environments(pixi.get("environments"), prefix, m)
    return m


def _read_feature(
    table: dict, feature: str, prefix: str, m: Manifest, environment: str | None = None
) -> None:
    _read_dep_tables(table, feature, None, prefix, m, environment)
    for sel, ttable in table.get("target", {}).items():
        _read_dep_tables(ttable, feature, sel, f"{prefix}target.{sel}.", m, environment)
    _read_dev(table.get("dev"), feature, f"{prefix}dev", m, environment)


def _read_package(pkg: dict, prefix: str, m: Manifest) -> None:
    """[package.{build,host,run}-dependencies], including target and if() variants."""
    found: list[Declaration] = []
    tables = ("build-dependencies", "host-dependencies", "run-dependencies")
    sources = [(pkg, None, prefix)] + [
        (t, sel, f"{prefix}target.{sel}.") for sel, t in pkg.get("target", {}).items()
    ]
    for table, sel, pre in sources:
        for tname in tables:
            deps = table.get(tname)
            if isinstance(deps, dict):
                _add_deps(deps, "conda", DEFAULT, f"package.{tname}", sel, f"{pre}{tname}", found, m, None)
    m.package_declarations = found


def _read_dev(dev: object, feature: str, toml_path: str, m: Manifest, environment: str | None) -> None:
    """[dev]: install the dependencies of a source package, not the package itself."""
    if not isinstance(dev, dict):
        return
    for name, spec in dev.items():
        path = spec.get("path") if isinstance(spec, dict) else None
        if path is not None and (m.path.parent / path).resolve() == m.path.parent.resolve():
            for d in m.package_declarations:
                m.declarations.append(
                    Declaration(
                        d.kind,
                        d.name,
                        feature,
                        d.table,
                        d.target_selector,
                        d.toml_path,
                        environment,
                        extras=d.extras,
                    )
                )
        else:
            m.diagnostics.append(
                Diagnostic(
                    "unsupported_manifest_construct",
                    f"dev package {name!r} is not the package of this manifest; its dependencies "
                    "are not analyzed",
                    f"{toml_path}.{name}",
                )
            )


def _read_dep_tables(
    table: dict, feature: str, selector: str | None, prefix: str, m: Manifest, environment: str | None
) -> None:
    for tname in DEP_TABLES:
        deps = table.get(tname)
        if isinstance(deps, dict):
            kind = "pypi" if tname == PYPI_TABLE else "conda"
            _add_deps(
                deps, kind, feature, tname, selector, f"{prefix}{tname}", m.declarations, m, environment
            )


def _add_deps(
    deps: dict,
    kind: str,
    feature: str,
    table: str,
    selector: str | None,
    toml_prefix: str,
    out: list[Declaration],
    m: Manifest,
    environment: str | None,
) -> None:
    for raw, value in deps.items():
        if raw.startswith("if(") and isinstance(value, dict):
            # Conditional dependencies: [dependencies."if(linux)"]
            if selector is not None:
                m.diagnostics.append(
                    Diagnostic(
                        "unsupported_manifest_construct",
                        "if() inside a target table is not supported",
                        f'{toml_prefix}."{raw}"',
                    )
                )
                continue
            _add_deps(value, kind, feature, table, raw, f'{toml_prefix}."{raw}"', out, m, environment)
            continue
        name = canonicalize_name(raw) if kind == "pypi" else raw.lower()
        path = value.get("path") if isinstance(value, dict) else None
        is_self = path is not None and (m.path.parent / path).resolve() == m.path.parent.resolve()
        extras = value.get("extras", []) if kind == "pypi" and isinstance(value, dict) else []
        out.append(
            Declaration(
                kind,
                name,
                feature,
                table,
                selector,
                f"{toml_prefix}.{raw}",
                environment,
                is_self,
                tuple(sorted(canonicalize_name(e) for e in extras if isinstance(e, str))),
            )
        )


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
    groups = data.get("dependency-groups", {})

    def add_group(feature: str, group: str, prefix: str, seen: tuple[str, ...]) -> None:
        for i, spec in enumerate(groups.get(group, [])):
            path = f"{prefix}[{i}]"
            if isinstance(spec, str):
                _add_pep508(spec, feature, "dependency-groups", path, m)
            elif isinstance(spec, dict) and isinstance(spec.get("include-group"), str):
                inc = spec["include-group"]
                if inc in seen or inc not in groups:
                    m.diagnostics.append(
                        Diagnostic("unsupported_manifest_construct", f"cannot include group {inc!r}", path)
                    )
                else:
                    add_group(feature, inc, f"{path}.{inc}", (*seen, inc))

    for group in groups:
        add_group(group, group, f"dependency-groups.{group}", (group,))


def _add_pep508(spec: str, feature: str, table: str, toml_path: str, m: Manifest) -> None:
    try:
        req = Requirement(spec)
    except InvalidRequirement:
        m.diagnostics.append(
            Diagnostic("unsupported_manifest_construct", f"cannot parse requirement {spec!r}", toml_path)
        )
        return
    extras = tuple(sorted(canonicalize_name(e) for e in req.extras))
    marker = str(req.marker) if req.marker is not None else None
    m.declarations.append(
        Declaration(
            "pypi", canonicalize_name(req.name), feature, table, None, toml_path, extras=extras, marker=marker
        )
    )


DEPENDENCY_TABLES = {"dependencies", "pypi-dependencies", "host-dependencies", "build-dependencies"}


def _only_dependencies(env: dict) -> bool:
    """True if a feature or inline environment holds dependency tables and nothing else."""
    if not env or not set(env) <= DEPENDENCY_TABLES | {"target"}:
        return False
    targets = env.get("target", {})
    return isinstance(targets, dict) and all(
        isinstance(t, dict) and set(t) <= DEPENDENCY_TABLES for t in targets.values()
    )


def _read_environments(envs: object, prefix: str, m: Manifest) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    if isinstance(envs, dict):
        for name, value in envs.items():
            if isinstance(value, list):
                features, no_default = list(value), False
            elif isinstance(value, dict):
                features = list(value.get("features", []))
                no_default = bool(value.get("no-default-feature", False))
                # Newer pixi: dependencies declared inline in the environment.
                _read_feature(value, "", f"{prefix}environments.{name}.", m, environment=name)
                if name != DEFAULT and _only_dependencies(value):
                    m.inline_only_environments.add(name)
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
        if d.environment is not None:
            if d.environment != environment:
                continue
        elif d.feature not in features:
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
