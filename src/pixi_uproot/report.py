"""Text and JSON output."""

from __future__ import annotations

import json
from collections import OrderedDict
from pathlib import Path

from .analyze import PairResult
from .manifest import DEP_TABLES
from .model import Declaration, key_str
from .plan import Plan

SCHEMA_VERSION = 1
TEXT_LIMIT = 50


def pair_json(r: PairResult) -> dict:
    return {
        "environment": r.environment,
        "platform": r.platform,
        "found_targets": [n.to_json(with_build=True) for n in r.found],
        "missing_targets": r.missing,
        "affected": [n.to_json() for n in r.affected],
        "roots_hit": [
            {
                "node": {"kind": h.node[0], "name": h.node[1]},
                "declarations": [d.to_json() for d in h.declarations],
                "paths": [[key_str(k) for k in p] for p in h.paths],
            }
            for h in r.roots_hit
        ],
        "orphans": None if r.orphans is None else [n.to_json() for n in r.orphans],
        "diagnostics": [{**d.to_json(), "blocks_apply": d in r.blocking} for d in r.diagnostics],
        "notes": r.notes,
    }


def to_json(
    targets: list[str],
    manifest: Path,
    lock: Path,
    results: list[PairResult],
    plan: Plan | None,
    warnings: list[str],
    apply: dict | None = None,
    lock_checked: bool = False,
) -> str:
    doc = {
        "schema_version": SCHEMA_VERSION,
        "targets": targets,
        "manifest": str(manifest),
        "lock": str(lock),
        "lock_checked": lock_checked,
        "warnings": warnings,
        "results": [pair_json(r) for r in results],
        "plan": None if plan is None else plan.to_json(),
    }
    if apply is not None:
        doc["apply"] = apply
    return json.dumps(doc, indent=2, ensure_ascii=False)


def _signature(r: PairResult) -> str:
    d = pair_json(r)
    del d["environment"], d["platform"]
    for diag in d["diagnostics"]:  # the pair name inside a source must not split groups
        diag["source"] = diag["source"].replace(r.pair, "<pair>")
        diag["message"] = diag["message"].replace(r.pair, "<pair>")
    return json.dumps(d, sort_keys=True)


def decl_label(d: Declaration) -> str:
    if d.table in DEP_TABLES:
        return f"[{d.toml_path.rsplit('.', 1)[0]}] {d.name}"
    return f"{d.toml_path} ({d.name})"


def _limited(nodes: list, limit: int = TEXT_LIMIT) -> str:
    shown = ", ".join(n.label() for n in nodes[:limit])
    if len(nodes) > limit:
        shown += f" and {len(nodes) - limit} more"
    return shown


def to_text(results: list[PairResult], plan: Plan | None, warnings: list[str]) -> str:
    out: list[str] = []
    groups: OrderedDict[str, list[PairResult]] = OrderedDict()
    not_found: list[str] = []
    for r in results:
        if not r.found:
            not_found.append(r.pair)
            continue
        groups.setdefault(_signature(r), []).append(r)

    for members in groups.values():
        r = members[0]
        nodes = {n.key: n for n in r.affected}
        out.append(", ".join(m.pair for m in members))
        for n in r.found:
            build = f" {n.build}" if n.build else ""
            out.append(f"Target   {n.kind}:{n.name} {n.version}{build}")
        if r.missing:
            out.append(f"Missing  {', '.join(r.missing)}")
        out.append("")
        out.append("Roots and paths")
        for h in r.roots_hit:
            for d in h.declarations:
                out.append(f"  {decl_label(d)}")
            for p in h.paths:
                if len(p) == 1:
                    out.append(f"    {nodes[p[0]].label()} (direct declaration)")
                else:
                    out.append("    " + " → ".join(nodes[k].label() for k in p))
        if not r.roots_hit:
            out.append("  (none)")
        out.append("")
        out.append(f"Target and its dependents ({len(r.affected)}): {_limited(r.affected)}")
        if r.orphans is not None:
            out.append(f"Orphaned ({len(r.orphans)}): {_limited(r.orphans) or '-'}")
        out.extend(r.notes)
        for d in r.diagnostics:
            flag = " [blocks apply]" if d in r.blocking else ""
            out.append(f"Diagnostic: {d.code}{flag}: {d.source}: {d.message}")
        out.append("")

    if not_found:
        out.append(f"Target not found: {', '.join(not_found)}")
        out.append("")

    if plan is not None and (plan.commands or plan.manual):
        out.append("Commands (preview, not executed)")
        for c in plan.commands:
            out.append("  " + " ".join(c.argv))
            parts = []
            for s in c.scope:
                tags = ["target" if s.has_target else "no target"]
                if not s.in_filter:
                    tags.append("OUTSIDE FILTER")
                parts.append(f"{s.pair} ({', '.join(tags)})")
            out.append("    scope: " + ", ".join(parts))
        for d, reason in plan.manual:
            out.append(f"  manual: {decl_label(d)}: {reason}")
        for n in plan.notes:
            out.append(f"Note: {n}")
        if plan.exceeds_filter:
            out.append("Warning: commands also change pairs outside the -e/-p filter.")
        if plan.apply_blockers:
            out.append(f"Blockers for writing: {len(plan.apply_blockers)} (see diagnostics).")
        out.append("--no-install leaves local environments out of sync with pixi.lock.")
        out.append("")

    out.extend(f"Warning: {w}" for w in warnings)
    out.append(
        "Built from pixi.lock without re-solving. The actual result is known only "
        "from the lock file after running the commands."
    )
    return "\n".join(out)
