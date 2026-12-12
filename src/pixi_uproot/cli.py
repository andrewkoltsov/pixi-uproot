"""Command line entry point: `pixi uproot <TARGET>...`."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__
from .analyze import PairResult, Target, analyze_pair
from .lockgraph import LockData, bind_roots
from .manifest import active_declarations, find_manifest, load_manifest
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
    p.add_argument("--version", action="version", version=f"pixi-uproot {__version__}")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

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
    for e, p in all_pairs:
        g = lock.graph(e, p)
        keys = {k for t in targets for k in t.keys() if k in g.nodes}
        presence[(e, p)] = bool(keys)
        if (e, p) not in selected:
            continue
        seen_keys |= keys
        if e not in manifest.environments:
            decls, diags = [], []
        else:
            decls, diags = active_declarations(manifest, e, p)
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
    for t in targets:
        found = [k for k in t.keys() if k in seen_keys]
        if not found:
            warnings.append(f"{t} not found in any selected environment/platform")
        elif t.kind is None and len(found) > 1:
            warnings.append(
                f"{t} matches both conda:{t.name} and pypi:{t.name}; use a conda: or pypi: prefix to pick one"
            )

    if not seen_keys:
        for w in warnings:
            print(f"warning: {w}", file=sys.stderr)
        if args.json:
            print(to_json([str(t) for t in targets], manifest_path, lock_path, results, None, warnings))
        return EXIT_NOT_FOUND

    plan = build_plan(manifest, manifest_path, results, all_pairs, presence)
    if args.json:
        print(to_json([str(t) for t in targets], manifest_path, lock_path, results, plan, warnings))
        for w in warnings:
            print(f"warning: {w}", file=sys.stderr)
    else:
        print(to_text(results, plan, warnings))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
