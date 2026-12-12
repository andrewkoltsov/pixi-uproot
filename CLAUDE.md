# pixi-uproot

pixi extension (`pixi uproot <pkg>` runs the `pixi-uproot` executable on PATH). For a package —
usually a transitive dependency with a CVE — it shows, per environment × platform, the installed
version, which manifest declarations pull it in and by what path, what would be orphaned, and the
`pixi remove` commands that would drop it, with their full scope. `--apply` (v0.2, experimental) runs them.

Spec (Russian): `docs/spec.md`. User-facing docs and coverage table: `README.md`.

## Commands

```bash
pixi run test        # pytest; or: pip install -e . pytest ruff && pytest
pixi run lint        # ruff check && ruff format --check
pixi run build       # rattler-build noarch package into ./output
UPROOT_CROSSCHECK="/path/to/pixi.toml::openssl,zstd" pytest tests/test_pixi_tree.py
```

## Layout

- `src/pixi_uproot/manifest.py` — manifest → declarations (feature, environment, table, target/if selector, toml path), environments
- `lockgraph.py` — pixi.lock (py-rattler) → per-pair graph; MatchSpec names, PyPI extras fixed point, markers for the target platform, PyPI→conda via purls then by name; `conda_source` depends parsed from lock text
- `analyze.py` — pure: affected / before / after / orphans / roots_hit / paths, diagnostics and which block apply
- `plan.py` — declarations → `pixi remove` argv grouped by flags, scope over all pairs, manual items
- `apply.py` — v0.2: blockers, `pixi lock --check`, hashes, sequential run, lock diff
- `report.py` — text and JSON (`schema_version: 1`); `cli.py` — argparse, exit codes 0–6
- `tests/lockgen.py` builds v6 lock files by hand; tests need no pixi or network.
  `tests/test_apply.py` uses a fake `pixi` script; `tests/test_pixi_tree.py` needs real pixi.

## Conventions

- Runtime deps only: python>=3.11, py-rattler>=0.30, packaging, tomli>=2.4 (TOML 1.1). Don't add more.
- Analysis and plan stay pure (no I/O); filesystem and subprocess only in `cli.py`/`apply.py`.
- Never edit pixi.toml/pixi.lock directly; only through the pixi CLI.
- Anything uncertain becomes a diagnostic, never a silent skip.
- Output text is English.

## Status (2026-12-12)

Built in a cloud session without pixi available, so:

- Not yet run against real pixi: `tests/test_pixi_tree.py` (format taken from pixi's
  `crates/pixi_cli/src/shared/tree.rs`) and `--apply` (only a fake pixi).
- Checked offline on committed lock files of prefix-dev/pixi, prefix-dev/rattler-build,
  conda/rattler, Quantco/glum, Quantco/dataframely, Quantco/metalearners: no blocking diagnostics.
- The dev `pixi.toml` has no `pixi.lock` yet.

## Next steps

1. `pixi install && pixi run test` — this also runs the pixi-tree cross-check; commit the new pixi.lock.
2. Cross-check on 2–3 Quodarca workspaces with `UPROOT_CROSSCHECK`; fix any mismatch.
3. On a throwaway copy of a real workspace, verify the `pixi remove` flags we generate:
   `--environment <env>` (inline env deps), `--platform`, `--pypi --feature`; check whether pixi
   passes anything extra to extensions; then try `--apply`.
4. Open: `conda-pypi-map` is not read; `pixi lock --check` network needs; `[dev]` to other packages.
5. Candidate v0.3: what-if via `pixi lock --dry-run --json --with-constraint "<pkg>>=<fixed>"`.
6. Launch plan phases 1–3 (team rollout, pixi upstream, PyPI/conda-forge) are in the Claude doc
   "pixi-uproot — план запуска"; license is not set until the employer agrees to open source.
