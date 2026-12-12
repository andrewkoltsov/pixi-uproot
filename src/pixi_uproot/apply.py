"""v0.2: execute the command plan through the pixi CLI, then diff the lock file."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .analyze import Target
from .lockgraph import LockData
from .plan import Plan

EXIT_DECLINED, EXIT_RESIDUAL, EXIT_BLOCKED = 4, 5, 6


def sha256(path: Path) -> str | None:
    """None if the file is missing or unreadable."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def blockers(plan: Plan, missing: list[str], ambiguous: list[str]) -> list[str]:
    """Reasons that stop --apply before anything is written."""
    out = []
    if plan.apply_blockers:
        out.append(f"{len(plan.apply_blockers)} diagnostics may change which declarations to remove")
    if plan.exceeds_filter:
        out.append("commands also change pairs outside -e/-p; rerun with wider -e/-p to accept that")
    if missing:
        out.append(f"targets not found anywhere: {missing}; check for typos")
    if ambiguous:
        out.append(f"ambiguous targets {ambiguous}: use a conda: or pypi: prefix")
    if plan.manual:
        out.append(f"{len(plan.manual)} declarations need manual changes")
    if not plan.commands:
        out.append("no commands to run")
    return out


@dataclass
class PackageDiff:
    removed: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        return {"removed": self.removed, "added": self.added, "changed": self.changed}

    def empty(self) -> bool:
        return not (self.removed or self.added or self.changed)


@dataclass
class LockDiff:
    pairs: dict[str, PackageDiff] = field(default_factory=dict)
    pairs_gone: list[str] = field(default_factory=list)
    pairs_new: list[str] = field(default_factory=list)
    target_left: list[str] = field(default_factory=list)  # pairs where a target is still present
    target_new: list[str] = field(default_factory=list)  # pairs where a target appeared

    def to_json(self) -> dict:
        return {
            "pairs": {k: v.to_json() for k, v in self.pairs.items() if not v.empty()},
            "pairs_gone": self.pairs_gone,
            "pairs_new": self.pairs_new,
            "target_left": self.target_left,
            "target_new": self.target_new,
        }


def _versions(lock: LockData, env: str, plat: str) -> dict[str, str]:
    g = lock.graph(env, plat)
    return {f"{k[0]}:{k[1]}": f"{n.version} {n.build}" if n.build else n.version for k, n in g.nodes.items()}


def diff_locks(old: LockData, new: LockData, targets: list[Target]) -> LockDiff:
    d = LockDiff()
    old_pairs, new_pairs = set(old.pairs()), set(new.pairs())
    d.pairs_gone = [f"{e}/{p}" for e, p in sorted(old_pairs - new_pairs)]
    d.pairs_new = [f"{e}/{p}" for e, p in sorted(new_pairs - old_pairs)]
    target_keys = {f"{k[0]}:{k[1]}" for t in targets for k in t.keys()}
    for env, plat in sorted(old_pairs | new_pairs):
        before = _versions(old, env, plat) if (env, plat) in old_pairs else {}
        after = _versions(new, env, plat) if (env, plat) in new_pairs else {}
        pd = PackageDiff(
            removed=sorted(f"{k} {before[k]}" for k in before.keys() - after.keys()),
            added=sorted(f"{k} {after[k]}" for k in after.keys() - before.keys()),
            changed=sorted(
                f"{k} {before[k]} -> {after[k]}"
                for k in before.keys() & after.keys()
                if before[k] != after[k]
            ),
        )
        d.pairs[f"{env}/{plat}"] = pd
        if target_keys & after.keys():
            d.target_left.append(f"{env}/{plat}")
            if target_keys & (after.keys() - before.keys()):  # a target that was not here before
                d.target_new.append(f"{env}/{plat}")
    return d


@dataclass
class Execution:
    done: list[list[str]] = field(default_factory=list)
    failed: list[str] | None = None
    failed_stderr: str = ""
    not_run: list[list[str]] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "done": self.done,
            "failed": self.failed,
            "failed_stderr": self.failed_stderr,
            "not_run": self.not_run,
        }


def git_dirty(paths: list[Path]) -> list[str]:
    git = shutil.which("git")
    if git is None:
        return []
    proc = subprocess.run(
        [git, "status", "--porcelain", "--", *[str(p) for p in paths]],
        cwd=paths[0].parent,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return []  # not a git repository
    return [line[3:] for line in proc.stdout.splitlines()]


def lock_check(pixi: str, manifest: Path) -> tuple[bool, str]:
    proc = subprocess.run(
        [pixi, "lock", "--check", "--manifest-path", str(manifest)], capture_output=True, text=True
    )
    return proc.returncode == 0, proc.stderr.strip()


def run_commands(pixi: str, plan: Plan) -> Execution:
    ex = Execution()
    argvs = [[pixi, *c.argv[1:]] for c in plan.commands]  # argv[0] is "pixi"
    for i, argv in enumerate(argvs):
        # pixi's own output goes to our stderr; stdout is reserved for the report
        proc = subprocess.run(argv, capture_output=True, text=True)
        sys.stderr.write(proc.stdout + proc.stderr)
        if proc.returncode != 0:
            ex.failed = plan.commands[i].argv
            ex.failed_stderr = proc.stderr.strip()
            ex.not_run = [c.argv for c in plan.commands[i + 1 :]]
            return ex
        ex.done.append(plan.commands[i].argv)
    return ex


def diff_text(d: LockDiff) -> list[str]:
    out = ["Lock file changes"]
    for pair, pd in d.pairs.items():
        if pd.empty():
            continue
        out.append(f"  {pair}")
        out += [f"    - {x}" for x in pd.removed]
        out += [f"    + {x}" for x in pd.added]
        out += [f"    ~ {x}" for x in pd.changed]
    if d.pairs_gone:
        out.append(f"  pairs gone: {', '.join(d.pairs_gone)}")
    if d.pairs_new:
        out.append(f"  pairs new: {', '.join(d.pairs_new)}")
    if len(out) == 1:
        out.append("  (none)")
    if d.target_new:
        out.append(f"Target appeared in: {', '.join(d.target_new)}")
    if d.target_left:
        out.append(f"Target still present in: {', '.join(d.target_left)}")
    else:
        out.append("Target removed from every pair. A changed version alone does not mean a CVE is fixed.")
    return out
