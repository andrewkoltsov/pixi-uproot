"""Command line entry point: `pixi uproot <TARGET>...`."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

from . import __version__
from .analyze import PairResult, Target, analyze_pair
from .apply import (
    EXIT_BLOCKED,
    EXIT_DECLINED,
    EXIT_RESIDUAL,
    blockers,
    diff_locks,
    diff_text,
    git_dirty,
    lock_check,
    run_commands,
    sha256,
)
from .lockgraph import LockData, apply_declaration_markers, bind_roots, resolve_pypi_name
from .manifest import active_declarations, find_manifest, load_manifest
from .model import Diagnostic
from .plan import build_plan
from .report import to_json, to_text

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_NOT_FOUND = 0, 1, 2, 3


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="pixi uproot",
        description="Show what pulls a package into a pixi workspace and what removing it would touch. "
        "Read-only: works offline from pixi.toml and pixi.lock.",
    )
    p.add_argument(
        "targets",
        nargs="+",
        metavar="TARGET",
        help="package name; prefix with conda: or pypi: to pick the kind",
    )
    p.add_argument("--manifest-path", type=Path, help="pixi.toml or pyproject.toml")
    p.add_argument("-e", "--environment", action="append", default=[], help="repeatable")
    p.add_argument("-p", "--platform", action="append", default=[], help="repeatable")
    p.add_argument("--json", action="store_true", help="one JSON document on stdout")
    p.add_argument("--no-orphans", action="store_true", help="do not compute orphans")
    p.add_argument("--apply", action="store_true", help="run the commands (v0.2)")
    p.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    p.add_argument("--version", action="version", version=f"pixi-uproot {__version__}")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.apply and args.json and not args.yes:
        print("error: --json --apply needs -y", file=sys.stderr)
        return EXIT_USAGE

    manifest_path = args.manifest_path
    if manifest_path is None and os.environ.get("PIXI_IN_SHELL") and os.environ.get("PIXI_PROJECT_MANIFEST"):
        manifest_path = Path(os.environ["PIXI_PROJECT_MANIFEST"])  # same rule as pixi itself
    if manifest_path is None:
        manifest_path = find_manifest(Path.cwd())
    if manifest_path is None or not manifest_path.is_file():
        print("error: no pixi.toml or pyproject.toml with [tool.pixi] found", file=sys.stderr)
        return EXIT_ERROR
    manifest_path = manifest_path.resolve()
    lock_path = manifest_path.parent / "pixi.lock"
    if not lock_path.is_file():
        print(f"error: {lock_path} not found; run `pixi lock` first", file=sys.stderr)
        return EXIT_ERROR

    try:
        # --apply: hashed before reading, so any later change (during analysis,
        # `pixi lock --check` or the prompt) is caught before writing.
        hashes = (sha256(manifest_path), sha256(lock_path)) if args.apply else None
        manifest = load_manifest(manifest_path)
        lock = LockData(lock_path)
    except Exception as exc:  # unreadable TOML or lock file
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    all_pairs = lock.pairs()
    envs = {e for e, _ in all_pairs}
    plats = {p for _, p in all_pairs}
    for e in args.environment:
        if e not in envs:
            print(f"error: unknown environment {e!r}; lock has {sorted(envs)}", file=sys.stderr)
            return EXIT_USAGE
    for pl in args.platform:
        if pl not in plats:
            print(f"error: unknown platform {pl!r}; lock has {sorted(plats)}", file=sys.stderr)
            return EXIT_USAGE

    targets = [Target.parse(t) for t in args.targets]
    selected = [
        (e, p)
        for e, p in all_pairs
        if (not args.environment or e in args.environment) and (not args.platform or p in args.platform)
    ]

    results: list[PairResult] = []
    presence: dict[tuple[str, str], bool] = {}
    seen_keys: set[tuple[str, str]] = set()
    active_by_pair: dict[tuple[str, str], list] = {}
    for e, p in all_pairs:
        if e not in manifest.environments:
            decls, diags = [], []
        else:
            decls, diags = active_declarations(manifest, e, p)
            decls, marker_diags = apply_declaration_markers(decls, lock.marker_environment(e, p))
            diags = [*diags, *marker_diags]
        active_by_pair[(e, p)] = decls
        root_extras: dict[str, set[str]] = {}
        for d in decls:
            if d.kind == "pypi" and d.extras:
                root_extras.setdefault(d.name, set()).update(d.extras)
        g = lock.graph(e, p, root_extras)
        diags = [_resolve_declaration_node(g, d) for d in diags]
        keys = {k for t in targets for k in t.keys() if k in g.nodes}
        presence[(e, p)] = bool(keys)
        if (e, p) not in selected:
            continue
        seen_keys |= keys
        roots, bind_diags = bind_roots(g, decls)
        results.append(
            analyze_pair(
                e,
                p,
                g,
                roots,
                targets,
                count_orphans=not args.no_orphans,
                extra_diagnostics=[*manifest.diagnostics, *diags, *bind_diags],
            )
        )

    warnings: list[str] = []
    missing: list[str] = []
    ambiguous: list[str] = []
    for t in targets:
        found = [k for k in t.keys() if k in seen_keys]
        if not found:
            missing.append(str(t))
            warnings.append(f"{t} not found in any selected environment/platform")
        elif t.kind is None and len(found) > 1:
            ambiguous.append(str(t))
            warnings.append(
                f"{t} matches both conda:{t.name} and pypi:{t.name}; use a conda: or pypi: prefix to pick one"
            )

    target_strs = [str(t) for t in targets]
    if not seen_keys:
        for w in warnings:
            print(f"warning: {w}", file=sys.stderr)
        if args.json:
            print(to_json(target_strs, manifest_path, lock_path, results, None, warnings))
        return EXIT_NOT_FOUND

    plan = build_plan(manifest, manifest_path, results, active_by_pair, presence)
    if args.apply:
        return run_apply(
            args, targets, manifest_path, lock_path, lock, results, plan, warnings, missing, ambiguous, hashes
        )
    if args.json:
        print(to_json(target_strs, manifest_path, lock_path, results, plan, warnings))
        for w in warnings:
            print(f"warning: {w}", file=sys.stderr)
    else:
        print(to_text(results, plan, warnings))
    return EXIT_OK


def _resolve_declaration_node(g, d):
    """A declaration diagnostic names (pypi, name); point it at the node pixi installs for it."""
    if len(d.nodes) == 1 and d.nodes[0][0] == "pypi":
        key, _ = resolve_pypi_name(g, d.nodes[0][1])
        if key is not None and key != d.nodes[0]:
            return Diagnostic(d.code, d.message, d.source, (key,))
    return d


def run_apply(
    args, targets, manifest_path, lock_path, lock, results, plan, warnings, missing, ambiguous, hashes
) -> int:
    target_strs = [str(t) for t in targets]
    state: dict = {"blocked": None, "git_dirty": [], "execution": None, "diff": None, "after_check": None}
    diff_lines: list[str] = []

    def emit(lock_checked: bool = False) -> None:
        if args.json:
            print(
                to_json(target_strs, manifest_path, lock_path, results, plan, warnings, state, lock_checked)
            )
        else:
            if state["blocked"]:
                print("Not applied:", file=sys.stderr)
                for r in state["blocked"]:
                    print(f"  - {r}", file=sys.stderr)
            ex = state["execution"]
            if ex is not None:
                print("Done:" if ex["failed"] is None else "Execution stopped:")
                for argv in ex["done"]:
                    print("  ok      " + " ".join(argv))
                if ex["failed"]:
                    print("  FAILED  " + " ".join(ex["failed"]))
                    print("    " + ex["failed_stderr"].replace("\n", "\n    "))
                for argv in ex["not_run"]:
                    print("  skipped " + " ".join(argv))
            if state["diff"] is not None:
                print("\n".join(diff_lines))

    if not args.json:
        print(to_text(results, plan, warnings))
        print(flush=True)  # the plan must be out before the [y/N] prompt on stderr, even when piped

    reasons = blockers(plan, missing, ambiguous)
    if reasons:
        state["blocked"] = reasons
        emit()
        return EXIT_BLOCKED

    pixi = shutil.which("pixi")
    if pixi is None:
        print("error: pixi not found on PATH", file=sys.stderr)
        return EXIT_ERROR
    ok, err = lock_check(pixi, manifest_path)
    if not ok:
        # pixi 0.86: a lock that satisfies the manifest passes offline; anything else is re-solved,
        # which needs the network.
        if "not up-to-date" in err:
            reason = "pixi.lock is not up to date with the manifest (pixi lock --check)"
        elif any(k in err for k in ("error sending request", "tcp connect", "Request failed")):
            reason = f"`pixi lock --check` could not re-solve without the network: {err}"
        else:
            reason = f"`pixi lock --check` failed: {err}"
        state["blocked"] = [reason]
        emit()
        return EXIT_BLOCKED

    state["git_dirty"] = git_dirty([manifest_path, lock_path])
    for f in state["git_dirty"]:
        print(f"warning: uncommitted changes in {f}", file=sys.stderr)

    if not args.yes:
        print(
            "pixi will re-solve after each command; versions of other packages may change.", file=sys.stderr
        )
        print(f"Run {len(plan.commands)} command(s)? [y/N] ", end="", file=sys.stderr, flush=True)
        if sys.stdin.readline().strip().lower() not in ("y", "yes"):
            return EXIT_DECLINED

    if (sha256(manifest_path), sha256(lock_path)) != hashes:  # None: gone or unreadable
        state["blocked"] = [
            "manifest or pixi.lock changed (or became unreadable) after the plan was built; run again"
        ]
        emit(lock_checked=True)
        return EXIT_BLOCKED

    ex = run_commands(pixi, plan)
    state["execution"] = ex.to_json()
    if ex.failed is not None:
        state["files_changed"] = {
            "manifest": sha256(manifest_path) != hashes[0],
            "lock": sha256(lock_path) != hashes[1],
        }
        emit(lock_checked=True)
        return EXIT_ERROR

    try:
        new_lock = LockData(lock_path)
    except Exception as exc:
        state["blocked"] = [f"cannot read the new pixi.lock: {exc}"]
        emit(lock_checked=True)
        return EXIT_ERROR
    diff = diff_locks(lock, new_lock, targets)
    state["diff"] = diff.to_json()
    diff_lines.extend(diff_text(diff))
    # The plan guards against the known ways `pixi remove` breaks a workspace; this catches the rest.
    ok, err = lock_check(pixi, manifest_path)
    state["after_check"] = {"ok": ok, "error": err if not ok else ""}
    if not ok:
        diff_lines.append(f"ERROR: `pixi lock --check` fails after the commands; fix the manifest:\n{err}")
    emit(lock_checked=True)
    if not ok:
        return EXIT_ERROR
    return EXIT_RESIDUAL if diff.target_left else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
