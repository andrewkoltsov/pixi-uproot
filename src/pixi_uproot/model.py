"""Shared data types."""

from __future__ import annotations

from dataclasses import dataclass, field

# Node key: (kind, normalized_name), kind is "conda" or "pypi".
NodeKey = tuple[str, str]


def key_str(key: NodeKey) -> str:
    return f"{key[0]}:{key[1]}"


@dataclass(frozen=True)
class Node:
    kind: str
    name: str
    version: str
    build: str | None = None

    @property
    def key(self) -> NodeKey:
        return (self.kind, self.name)

    def to_json(self, with_build: bool = False) -> dict:
        d = {"kind": self.kind, "name": self.name, "version": self.version}
        if with_build and self.build is not None:
            d["build"] = self.build
        return d

    def label(self) -> str:
        return f"{self.name} {self.version}"


@dataclass(frozen=True)
class Diagnostic:
    code: str
    message: str
    source: str  # where it came from: toml path, package key, edge "a -> b"
    nodes: tuple[NodeKey, ...] = ()  # nodes involved, used to decide if it blocks

    def to_json(self) -> dict:
        return {"code": self.code, "message": self.message, "source": self.source}


@dataclass
class Graph:
    """Dependency graph of one environment x platform pair."""

    nodes: dict[NodeKey, Node] = field(default_factory=dict)
    edges: dict[NodeKey, set[NodeKey]] = field(default_factory=dict)
    diagnostics: list[Diagnostic] = field(default_factory=list)
    # conda node -> PyPI names it provides (from purls)
    purls: dict[NodeKey, set[str]] = field(default_factory=dict)

    def add_edge(self, a: NodeKey, b: NodeKey) -> None:
        self.edges.setdefault(a, set()).add(b)

    def reverse(self) -> dict[NodeKey, set[NodeKey]]:
        rev: dict[NodeKey, set[NodeKey]] = {k: set() for k in self.nodes}
        for a, bs in self.edges.items():
            for b in bs:
                rev.setdefault(b, set()).add(a)
        return rev


@dataclass(frozen=True)
class Declaration:
    """One dependency declaration in the manifest."""

    kind: str  # conda | pypi
    name: str  # normalized
    feature: str  # "default" for top level
    table: str  # dependencies | host-dependencies | build-dependencies | pypi-dependencies | ...
    target_selector: str | None
    toml_path: str
    environment: str | None = None  # set for dependencies declared inside [environments.<env>]
    self_package: bool = False  # `{ path = "." }`: the workspace's own package
    extras: tuple[str, ...] = ()  # PyPI extras requested by the declaration, normalized
    marker: str | None = None  # PEP 508 environment marker of the declaration

    def to_json(self) -> dict:
        return {
            "environment": self.environment,
            "feature": self.feature or None,
            "table": self.table,
            "target_selector": self.target_selector,
            "toml_path": self.toml_path,
        }
