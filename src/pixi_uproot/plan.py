"""Command preview: affected declarations -> `pixi remove` commands with their full scope."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .analyze import PairResult
from .manifest import Manifest, active_declarations
from .model import Declaration

# `--host`/`--build` are missing from `pixi remove --help` but work (checked on pixi 0.86), with
# --feature and --platform too.
TABLE_FLAGS = {
    "dependencies": [],
    "host-dependencies": ["--host"],
    "build-dependencies": ["--build"],
    "pypi-dependencies": ["--pypi"],
    "project.dependencies": ["--pypi"],
    "project.optional-dependencies": ["--pypi"],
}

# Checked on pixi 0.86: `pixi remove --pypi --feature <group>` does edit [dependency-groups], but it
# ignores the `default` group, leaves environments that select an emptied group dangling, and
# `include-group` widens the scope beyond what we compute. Kept manual.
MANUAL_TABLES = {
    "dependency-groups": "pixi remove handles [dependency-groups] only partly (default group, "
    "include-group, emptied groups); edit by hand",
}


@dataclass
class ScopeEntry:
    pair: str
    in_filter: bool
    has_target: bool

    def to_json(self) -> dict:
        return {"pair": self.pair, "in_filter": self.in_filter, "has_target": self.has_target}


@dataclass
class Command:
    argv: list[str]
    declarations: list[Declaration]
    scope: list[ScopeEntry]


@dataclass
class Plan:
    commands: list[Command] = field(default_factory=list)
    manual: list[tuple[Declaration, str]] = field(default_factory=list)
    exceeds_filter: bool = False
    apply_blockers: list[tuple[str, dict]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "commands": [
                {
                    "argv": c.argv,
                    "declarations": [d.to_json() for d in c.declarations],
                    "scope": [s.to_json() for s in c.scope],
                }
                for c in self.commands
            ],
            "manual": [{"declaration": d.to_json(), "reason": r} for d, r in self.manual],
            "exceeds_filter": self.exceeds_filter,
            "apply_blockers": [{"pair": p, **d} for p, d in self.apply_blockers],
            "notes": self.notes,
        }


def flags_for(d: Declaration, all_decls: list[Declaration]) -> tuple[list[str] | None, str]:
    """Flags for `pixi remove`, or (None, reason) if the declaration needs manual handling."""
    if d.self_package:
        return None, "the workspace's own package; change its own dependencies instead"
    if d.table.startswith("package."):
        return None, "declared in [package] and installed through [dev]; edit the manifest by hand"
    if d.table in MANUAL_TABLES:
        return None, MANUAL_TABLES[d.table]
    if d.table not in TABLE_FLAGS:
        return None, f"no `pixi remove` flag for table {d.table}"
    flags = list(TABLE_FLAGS[d.table])
    if d.environment is not None:
        if d.table in ("host-dependencies", "build-dependencies"):
            return None, "pixi remove rejects --environment together with --host/--build"
        flags += ["--environment", d.environment]
    elif d.feature != "default":
        flags += ["--feature", d.feature]
    if d.target_selector is not None:
        if "-" not in d.target_selector or d.target_selector.startswith("if("):
            return None, f"target selector {d.target_selector!r} cannot be expressed with --platform"
        flags += ["--platform", d.target_selector]
    same = [
        o
        for o in all_decls
        if o.name == d.name
        and o.feature == d.feature
        and o.target_selector == d.target_selector
        and o.table != d.table
        and TABLE_FLAGS.get(o.table) == TABLE_FLAGS[d.table]
    ]
    if same:
        return None, "same name in several tables of one feature; unclear which one pixi removes"
    return flags, ""


def build_plan(
    manifest: Manifest,
    manifest_path: Path,
    results: list[PairResult],
    all_pairs: list[tuple[str, str]],
    target_presence: dict[tuple[str, str], bool],
) -> Plan:
    plan = Plan()
    in_filter = {(r.environment, r.platform) for r in results}

    decls: dict[str, Declaration] = {}
    for r in results:
        for hit in r.roots_hit:
            for d in hit.declarations:
                decls[d.toml_path] = d
        for diag in r.blocking:
            plan.apply_blockers.append((r.pair, diag.to_json()))

    # Where each declaration is active across the whole workspace.
    active_in: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for env, plat in all_pairs:
        active, _ = active_declarations(manifest, env, plat)
        for d in active:
            if d.toml_path in decls:
                active_in[d.toml_path].append((env, plat))

    groups: dict[tuple[str, ...], list[Declaration]] = defaultdict(list)
    for path in sorted(decls):
        d = decls[path]
        flags, reason = flags_for(d, manifest.declarations)
        if flags is None:
            plan.manual.append((d, reason))
        else:
            groups[tuple(flags)].append(d)

    for flags, ds in sorted(groups.items()):
        names = sorted({d.name for d in ds})
        argv = ["pixi", "remove", "--no-install", "--manifest-path", str(manifest_path), *flags, *names]
        pairs = sorted({p for d in ds for p in active_in[d.toml_path]})
        scope = [
            ScopeEntry(f"{e}/{p}", (e, p) in in_filter, target_presence.get((e, p), False)) for e, p in pairs
        ]
        plan.commands.append(Command(argv, ds, scope))

    removed = {d.toml_path for c in plan.commands for d in c.declarations}
    for env in sorted(manifest.inline_only_environments):
        inline = [d.toml_path for d in manifest.declarations if d.environment == env]
        if inline and set(inline) <= removed:
            plan.notes.append(
                f"environment {env} is defined only by the inline dependencies removed here: "
                "pixi drops it from the manifest, and `pixi lock` then drops it from pixi.lock"
            )

    plan.exceeds_filter = any(not s.in_filter for c in plan.commands for s in c.scope)
    return plan
