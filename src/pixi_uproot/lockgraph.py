"""pixi.lock -> dependency graph of one environment x platform pair (py-rattler)."""

from __future__ import annotations

import json
import re
from collections import deque
from pathlib import Path

from packaging.markers import Marker, UndefinedEnvironmentName
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from rattler import LockFile, MatchSpec

from .model import Declaration, Diagnostic, Graph, Node, NodeKey

# platform os part -> (sys_platform, platform_system, os_name)
_OS = {
    "linux": ("linux", "Linux", "posix"),
    "osx": ("darwin", "Darwin", "posix"),
    "win": ("win32", "Windows", "nt"),
    "emscripten": ("emscripten", "Emscripten", "posix"),
}
# platform arch part -> platform_machine, per os
_MACHINE = {
    ("linux", "64"): "x86_64",
    ("linux", "32"): "i686",
    ("linux", "aarch64"): "aarch64",
    ("linux", "ppc64le"): "ppc64le",
    ("linux", "s390x"): "s390x",
    ("linux", "armv7l"): "armv7l",
    ("osx", "64"): "x86_64",
    ("osx", "arm64"): "arm64",
    ("win", "64"): "AMD64",
    ("win", "32"): "x86",
    ("win", "arm64"): "ARM64",
    ("emscripten", "wasm32"): "wasm32",
}


class LockData:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = LockFile.from_path(path)
        self._sources: tuple[dict, dict] | None = None

    def source_packages(self, environment: str, platform: str) -> list[tuple[str, list[str]]]:
        """Conda source packages of a pair as (name, depends).

        py-rattler 0.30 exposes neither version nor depends of source packages, so they are
        read from the lock file text.
        """
        if self._sources is None:
            self._sources = parse_source_packages(self.path.read_text(encoding="utf-8"))
        refs, depends = self._sources
        out = []
        for ref in refs.get((environment, platform), []):
            name = ref.split(" @ ", 1)[0].split("[", 1)[0].strip()
            out.append((name, depends.get(ref, [])))
        return out

    def pairs(self) -> list[tuple[str, str]]:
        out = []
        for name, env in self.lock.environments():
            for p in env.platforms():
                out.append((name, str(p)))
        return sorted(out)

    def marker_environment(self, environment: str, platform: str) -> dict[str, str] | None:
        env = self.lock.environment(environment)
        plat = next(p for p in env.platforms() if str(p) == platform)
        for r in env.conda_repodata_records_for_platform(plat) or []:
            if r.name.normalized == "python":
                return marker_environment(platform, str(r.version))
        return None

    def graph(self, environment: str, platform: str, root_extras: dict[str, set[str]] | None = None) -> Graph:
        """root_extras: PyPI name -> extras the manifest requests for it in this pair."""
        env = self.lock.environment(environment)
        plat = next(p for p in env.platforms() if str(p) == platform)
        conda = env.conda_repodata_records_for_platform(plat) or []
        pypi = env.pypi_packages_for_platform(plat) or []
        has_source = any(type(p).__name__ == "CondaLockedSourcePackage" for p in env.packages(plat) or [])
        sources = self.source_packages(environment, platform) if has_source else []
        return build_graph(conda, pypi, platform, sources, root_extras)


def marker_environment(platform: str, python_version: str | None) -> dict[str, str] | None:
    """Full marker environment for the target pair, independent of the host. None if no python."""
    if python_version is None:
        return None
    os_part, _, arch = platform.partition("-")
    sys_platform, system, os_name = _OS.get(os_part, ("", "", ""))
    parts = python_version.split(".")
    return {
        "python_version": ".".join(parts[:2]),
        "python_full_version": python_version,
        "implementation_name": "cpython",
        "implementation_version": python_version,
        "platform_python_implementation": "CPython",
        "sys_platform": sys_platform,
        "platform_system": system,
        "os_name": os_name,
        "platform_machine": _MACHINE.get((os_part, arch), arch),
        "platform_release": "",
        "platform_version": "",
    }


def _yaml_scalar(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith('"'):
        return json.loads(raw)
    if raw.startswith("'") and raw.endswith("'"):
        return raw[1:-1].replace("''", "'")
    return raw


def parse_source_packages(text: str) -> tuple[dict[tuple[str, str], list[str]], dict[str, list[str]]]:
    """Line scan of pixi.lock v7 for `conda_source` entries.

    Returns ((environment, platform) -> source refs, source ref -> depends).
    """
    refs: dict[tuple[str, str], list[str]] = {}
    depends: dict[str, list[str]] = {}
    section = None
    env = plat = None
    in_env_packages = False
    current: str | None = None
    in_depends = False
    for line in text.splitlines():
        if line and not line.startswith((" ", "-")):
            section = line.rstrip(":")
            continue
        if section == "environments":
            if line.startswith("  ") and not line.startswith("   ") and line.endswith(":"):
                env, in_env_packages = _yaml_scalar(line.strip()[:-1]), False
            elif line == "    packages:":
                in_env_packages = True
            elif line.startswith("    ") and not line.startswith("     "):
                in_env_packages = False
            elif in_env_packages and line.startswith("      ") and not line.startswith("      -"):
                plat = _yaml_scalar(line.strip().rstrip(":"))
            elif in_env_packages and line.startswith("      - conda_source: ") and env and plat:
                refs.setdefault((env, plat), []).append(_yaml_scalar(line[len("      - conda_source: ") :]))
        elif section == "packages":
            if line.startswith("- "):
                current = (
                    _yaml_scalar(line[len("- conda_source: ") :])
                    if line.startswith("- conda_source: ")
                    else None
                )
                in_depends = False
            elif current is None:
                continue
            elif line == "  depends:":
                in_depends = True
                depends[current] = []
            elif in_depends and line.startswith("  - "):
                depends[current].append(_yaml_scalar(line[4:]))
            elif not line.startswith("    "):
                in_depends = False
    return refs, depends


def build_graph(
    conda_records: list,
    pypi_records: list,
    platform: str,
    sources: list[tuple[str, list[str]]] = (),
    root_extras: dict[str, set[str]] | None = None,
) -> Graph:
    g = Graph()
    python_version: str | None = None

    for r in conda_records:
        name = r.name.normalized
        node = Node("conda", name, str(r.version), str(r.build))
        g.nodes[node.key] = node
        if name == "python":
            python_version = str(r.version)
        purls = json.loads(r.to_json()).get("purls") or []
        names = {
            canonicalize_name(re.split(r"[@?#]", p[len("pkg:pypi/") :])[0])
            for p in purls
            if p.startswith("pkg:pypi/")
        }
        if names:
            g.purls[node.key] = names

    for name, _ in sources:
        node = Node("conda", name.lower(), "source")
        g.nodes[node.key] = node

    conda_deps = [(("conda", r.name.normalized), list(r.depends)) for r in conda_records]
    conda_deps += [(("conda", name.lower()), deps) for name, deps in sources]
    for src, deps in conda_deps:
        for dep in deps:
            spec = MatchSpec(dep)
            if spec.name is None:
                continue
            dname = spec.name.normalized
            if dname.startswith("__"):
                continue  # virtual package
            dkey = ("conda", dname)
            if dkey in g.nodes:
                g.add_edge(src, dkey)
            else:
                g.diagnostics.append(
                    Diagnostic(
                        "unresolved_dependency",
                        f"{dep!r} does not match any package in the pair",
                        f"conda:{src[1]}",
                        (src,),
                    )
                )

    pypi_reqs: dict[NodeKey, list[str]] = {}
    for r in pypi_records:
        node = Node("pypi", canonicalize_name(r.name), str(r.version))
        g.nodes[node.key] = node
        pypi_reqs[node.key] = list(r.requires_dist or [])

    _add_pypi_edges(g, pypi_reqs, marker_environment(platform, python_version), root_extras or {})
    return g


def resolve_pypi_name(g: Graph, name: str) -> tuple[NodeKey | None, bool]:
    """PyPI name -> node. Returns (key, by_name_only)."""
    if ("pypi", name) in g.nodes:
        return ("pypi", name), False
    for key, names in sorted(g.purls.items()):
        if name in names:
            return key, False
    if ("conda", name) in g.nodes:
        return ("conda", name), True
    return None, False


def _add_pypi_edges(
    g: Graph, reqs: dict[NodeKey, list[str]], menv: dict[str, str] | None, root_extras: dict[str, set[str]]
) -> None:
    """Add PyPI edges, propagating activated extras (seeded from the manifest) to a fixed point."""
    extras: dict[NodeKey, set[str]] = {k: set(root_extras.get(k[1], ())) for k in reqs}
    processed: dict[NodeKey, set[str]] = {}
    queue = deque(sorted(reqs))
    seen_diag: set[tuple] = set()

    def diag(code: str, msg: str, src: NodeKey, dst: NodeKey | None) -> None:
        sig = (code, src, dst, msg)
        if sig in seen_diag:
            return
        seen_diag.add(sig)
        nodes = (src,) if dst is None else (src, dst)
        source = f"pypi:{src[1]}" if dst is None else f"pypi:{src[1]} -> {dst[0]}:{dst[1]}"
        g.diagnostics.append(Diagnostic(code, msg, source, nodes))

    while queue:
        src = queue.popleft()
        active = {""} | extras[src]
        new_extras = active - processed.get(src, set())
        if not new_extras:
            continue
        processed.setdefault(src, set()).update(new_extras)
        for raw in reqs[src]:
            try:
                req = Requirement(raw)
            except InvalidRequirement:
                diag("unresolved_dependency", f"cannot parse requirement {raw!r}", src, None)
                continue
            applies, undetermined = _marker_applies(req, new_extras, menv)
            if not applies:
                continue
            dname = canonicalize_name(req.name)
            dkey, by_name = resolve_pypi_name(g, dname)
            if dkey is None:
                if not undetermined:
                    diag(
                        "unresolved_dependency", f"{raw!r} does not match any package in the pair", src, None
                    )
                continue
            g.add_edge(src, dkey)
            if undetermined:
                diag("marker_undetermined", f"marker of {raw!r} could not be evaluated", src, dkey)
            if by_name:
                diag("pypi_conda_by_name", f"{req.name} matched conda:{dkey[1]} by name only", src, dkey)
            if dkey[0] == "pypi" and req.extras:
                add = {canonicalize_name(e) for e in req.extras} - extras[dkey]
                if add:
                    extras[dkey] |= add
                    queue.append(dkey)


def _marker_applies(req: Requirement, extras: set[str], menv: dict[str, str] | None) -> tuple[bool, bool]:
    """(applies, undetermined) for a requirement under any of the given extras ("" = none)."""
    return marker_applies(req.marker, extras, menv)


def apply_declaration_markers(
    decls: list[Declaration], menv: dict[str, str] | None
) -> tuple[list[Declaration], list[Diagnostic]]:
    """Drop declarations whose PEP 508 marker is false for the pair; flag undetermined ones."""
    out: list[Declaration] = []
    diags: list[Diagnostic] = []
    for d in decls:
        if d.marker is None:
            out.append(d)
            continue
        applies, undetermined = marker_applies(Marker(d.marker), {""}, menv)
        if not applies:
            continue
        out.append(d)
        if undetermined:
            diags.append(
                Diagnostic(
                    "marker_undetermined",
                    f"marker {d.marker!r} of the declaration could not be evaluated",
                    d.toml_path,
                    ((d.kind, d.name),),
                )
            )
    return out, diags


def marker_applies(marker: Marker | None, extras: set[str], menv: dict[str, str] | None) -> tuple[bool, bool]:
    """(applies, undetermined) of a marker under any of the given extras ("" = none).

    Fields the target pair does not fix (platform_release, platform_version; everything but
    `extra` when the pair has no python) are unknown: comparisons on them are evaluated with
    three-valued logic, and an unknown result keeps the edge as undetermined."""
    if marker is None:
        return ("" in extras), False
    unknown = set(_UNKNOWN_FIELDS) if menv is not None else set(_ALL_FIELDS)
    results = set()
    for extra in sorted(extras):
        env = {**(menv or {}), "extra": extra}
        results.add(_eval3(marker, env, unknown))
    if True in results:
        return True, False
    if None in results:
        return True, True
    return False, False


def _eval3(marker: Marker, env: dict[str, str], unknown: set[str]) -> bool | None:
    tree = getattr(marker, "_markers", None)
    if not isinstance(tree, list):  # packaging internals changed: be conservative
        return None if _ENV_VAR.search(str(marker)) else marker.evaluate(env)
    try:
        return _eval_tree(tree, env, unknown)
    except (AttributeError, TypeError, ValueError, UndefinedEnvironmentName):
        return None


def _eval_tree(tree: list, env: dict[str, str], unknown: set[str]) -> bool | None:
    """Kleene logic over packaging's marker tree: `and` binds tighter than `or`."""
    groups: list[list[bool | None]] = [[]]
    for item in tree:
        if item == "or":
            groups.append([])
        elif item == "and":
            continue
        elif isinstance(item, list):
            groups[-1].append(_eval_tree(item, env, unknown))
        else:
            lhs, op, rhs = item
            names = {x.value for x in (lhs, rhs) if type(x).__name__ == "Variable"}
            if names & unknown:
                groups[-1].append(None)
            else:
                atom = Marker(f"{lhs.serialize()} {op.serialize()} {rhs.serialize()}")
                groups[-1].append(atom.evaluate(env))
    values = [_and3(g) for g in groups]
    if True in values:
        return True
    return None if None in values else False


def _and3(values: list[bool | None]) -> bool | None:
    if False in values:
        return False
    return None if None in values else True


_UNKNOWN_FIELDS = ("platform_release", "platform_version")
_ALL_FIELDS = (
    "python_version",
    "python_full_version",
    "implementation_name",
    "implementation_version",
    "platform_python_implementation",
    "sys_platform",
    "platform_system",
    "os_name",
    "platform_machine",
    "platform_release",
    "platform_version",
)
_ENV_VAR = re.compile(
    r"\b(python_version|python_full_version|implementation_name|implementation_version|"
    r"platform_python_implementation|sys_platform|platform_system|os_name|platform_machine|"
    r"platform_release|platform_version)\b"
)


def bind_roots(g: Graph, declarations: list) -> tuple[dict[NodeKey, list], list[Diagnostic]]:
    """Map active manifest declarations to graph nodes."""
    roots: dict[NodeKey, list] = {}
    diags: list[Diagnostic] = []
    for d in declarations:
        if d.kind == "conda":
            key = ("conda", d.name)
            if key not in g.nodes:
                continue
        else:
            key, by_name = resolve_pypi_name(g, d.name)
            if key is None:
                continue
            if by_name:
                diags.append(
                    Diagnostic(
                        "pypi_conda_by_name",
                        f"{d.name} matched conda:{key[1]} by name only",
                        d.toml_path,
                        (key, key),
                    )
                )
        roots.setdefault(key, []).append(d)
    return roots, diags
