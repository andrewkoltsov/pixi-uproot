"""Analysis of one environment x platform pair. Pure functions, no I/O."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from packaging.utils import canonicalize_name

from .model import Declaration, Diagnostic, Graph, Node, NodeKey, key_str


@dataclass(frozen=True)
class Target:
    kind: str | None  # None = match both conda and PyPI
    name: str  # as typed, without prefix

    @classmethod
    def parse(cls, raw: str) -> Target:
        kind, sep, name = raw.partition(":")
        if sep and kind in ("conda", "pypi"):
            return cls(kind, name)
        return cls(None, raw)

    def keys(self) -> list[NodeKey]:
        out: list[NodeKey] = []
        if self.kind in (None, "conda"):
            out.append(("conda", self.name.lower()))
        if self.kind in (None, "pypi"):
            out.append(("pypi", canonicalize_name(self.name)))
        return out

    def __str__(self) -> str:
        return f"{self.kind}:{self.name}" if self.kind else self.name


@dataclass
class RootHit:
    node: NodeKey
    declarations: list[Declaration]
    paths: list[list[NodeKey]]


@dataclass
class PairResult:
    environment: str
    platform: str
    found: list[Node] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    affected: list[Node] = field(default_factory=list)
    roots_hit: list[RootHit] = field(default_factory=list)
    orphans: list[Node] | None = None
    diagnostics: list[Diagnostic] = field(default_factory=list)
    blocking: list[Diagnostic] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def pair(self) -> str:
        return f"{self.environment}/{self.platform}"


def reachable(
    adj: dict[NodeKey, set[NodeKey]], start: set[NodeKey], exclude: set[NodeKey] = frozenset()
) -> set[NodeKey]:  # type: ignore[assignment]
    seen = {s for s in start if s not in exclude}
    queue = deque(sorted(seen))
    while queue:
        n = queue.popleft()
        for m in sorted(adj.get(n, ())):
            if m not in seen and m not in exclude:
                seen.add(m)
                queue.append(m)
    return seen


def shortest_paths_to(rev: dict[NodeKey, set[NodeKey]], target: NodeKey) -> dict[NodeKey, NodeKey]:
    """Reverse BFS from target. Returns successor map: node -> next node towards target."""
    nxt: dict[NodeKey, NodeKey] = {}
    seen = {target}
    queue = deque([target])
    while queue:
        n = queue.popleft()
        for m in sorted(rev.get(n, ())):
            if m not in seen:
                seen.add(m)
                nxt[m] = n
                queue.append(m)
    return nxt


def analyze_pair(
    environment: str,
    platform: str,
    g: Graph,
    roots: dict[NodeKey, list[Declaration]],
    targets: list[Target],
    count_orphans: bool = True,
    extra_diagnostics: list[Diagnostic] | None = None,
) -> PairResult:
    res = PairResult(environment, platform)
    res.diagnostics = list(g.diagnostics) + list(extra_diagnostics or [])

    found_keys: set[NodeKey] = set()
    for t in targets:
        hits = [k for k in t.keys() if k in g.nodes]
        if hits:
            found_keys.update(hits)
        else:
            res.missing.append(str(t))
    res.found = [g.nodes[k] for k in sorted(found_keys)]

    rev = g.reverse()
    R = set(roots)
    T = found_keys
    affected = reachable(rev, T)
    before = reachable(g.edges, R)
    roots_hit = R & affected
    res.affected = [g.nodes[k] for k in sorted(affected)]

    if count_orphans:
        after = reachable(g.edges, R - affected, exclude=affected)
        res.orphans = [g.nodes[k] for k in sorted((before - after) - affected)]

    baseline = sorted(set(g.nodes) - before)
    if baseline:
        names = ", ".join(key_str(k) for k in baseline[:10])
        more = f" and {len(baseline) - 10} more" if len(baseline) > 10 else ""
        res.diagnostics.append(
            Diagnostic(
                "unreachable_baseline",
                f"{len(baseline)} packages are not reachable from manifest roots: {names}{more}",
                res.pair,
                tuple(baseline),
            )
        )

    # Paths: one explaining path per (root, target).
    succ = {t: shortest_paths_to(rev, t) for t in sorted(T)}
    for r in sorted(roots_hit):
        paths = []
        for t in sorted(T):
            if r == t:
                paths.append([t])
            elif r in succ[t]:
                path = [r]
                while path[-1] != t:
                    path.append(succ[t][path[-1]])
                paths.append(path)
        res.roots_hit.append(RootHit(r, roots[r], paths))

    for t in sorted(T):
        reaching = [r for r in sorted(roots_hit) if r != t and r in succ[t]]
        if t not in R and not reaching:
            res.diagnostics.append(
                Diagnostic(
                    "target_unreachable",
                    f"{key_str(t)} is in the lock file but no manifest root leads to it",
                    res.pair,
                    (t,),
                )
            )
        if t in R and reaching:
            via = ", ".join(g.nodes[r].name for r in reaching)
            res.notes.append(
                f"Removing only the direct declaration of {g.nodes[t].name} leaves a path through {via}."
            )

    res.blocking = [d for d in res.diagnostics if _blocks(d, affected, before)]
    return res


def _blocks(d: Diagnostic, affected: set[NodeKey], before: set[NodeKey]) -> bool:
    if d.code in ("unsupported_manifest_construct", "target_unreachable"):
        return True
    if d.code == "unresolved_dependency":
        return bool(d.nodes) and d.nodes[0] in (affected | before)
    if d.code in ("marker_undetermined", "pypi_conda_by_name"):
        # edge diagnostics carry (src, dst); a root declaration's marker carries its own node
        return bool(d.nodes) and d.nodes[-1] in affected
    return False
