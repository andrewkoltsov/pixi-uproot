# pixi-uproot

pixi extension (`pixi uproot <pkg>` runs the `pixi-uproot` executable on PATH). For a package —
usually a transitive dependency with a CVE — it shows, per environment × platform, the installed
version, which manifest declarations pull it in and by what path, what would be orphaned, and the
`pixi remove` commands that would drop it, with their full scope. `--apply` (v0.2) runs them.

Spec (Russian): `docs/spec.md`. User-facing docs and coverage table: `README.md`.

## Commands

```bash
pixi run test        # pytest; or: pip install -e . pytest ruff && pytest
pixi run lint        # ruff check && ruff format --check
pixi run build       # rattler-build noarch package into ./output
UPROOT_CROSSCHECK="/path/to/pixi.toml::openssl,zstd" pytest tests/test_pixi_tree.py
UPROOT_REAL_PIXI=1 pixi run pytest tests/test_real_pixi.py   # --apply on real pixi, needs network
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

Checked locally with pixi 0.86.0 (`~/.pixi/bin`); scratch workspaces live in `.tmp/` (ignored).

- `pixi run test` and `lint` pass; `test_pixi_tree.py` runs. Under `pixi run`, pixi exports
  `PIXI_IN_SHELL`/`PIXI_PROJECT_MANIFEST`; `tests/conftest.py` hides them.
- Cross-check against `pixi tree --json --invert` on clones of prefix-dev/pixi, rattler-build,
  Quantco/glum, Quantco/dataframely (13 packages): no mismatch. No Quodarca workspace uses pixi yet.
- `pixi tree --json --invert`: format as assumed; no match → exit 1, "no packages match" in stderr.
  The pattern also matches PyPI packages (`kind: pypi`).
- `pixi remove`: `--environment` (inline `[environments.<env>.dependencies]`), `--platform`,
  `--pypi --feature` (pixi tables, `project.optional-dependencies`) and the undocumented
  `--host`/`--build` hit exactly the expected table. `--host/--build` with `--environment` are
  rejected (manual). `[dependency-groups]` stay manual: pixi ignores the `default` group and
  leaves emptied groups referenced; `include-group` is expanded for analysis. Removing the last dependency of a feature
  that environments use (or of an inline-only environment) makes pixi drop the feature/environment
  and leave the references, so the workspace breaks: such declarations go to manual.
- `pixi lock --check`: exit 1 with "lock file not up-to-date"; offline OK when the lock satisfies
  the manifest, otherwise it re-solves and needs the network.
- pixi runs extensions as `pixi-uproot <args>` with nothing extra and no PIXI_* variables, and
  passes the exit code through.
- `pixi global install` needs an absolute channel path (`"$PWD/output"`).
- `--apply` checked on throwaway workspaces and a glum clone: run, decline, block outside the
  filter (6), manifest changed before confirmation (6).

Codex reviews (2026-12-12, `.review/` is Andrey's, gitignored) led to: root PyPI extras seeded
into the graph, hashes taken before reading for `--apply`, `platform_release`/`platform_version`
markers → `marker_undetermined`, `target_new` on a target swap, a Windows-capable fake pixi.
Second review: PEP 508 markers of declarations evaluated per pair (`apply_declaration_markers`),
markers evaluated with three-valued logic (`_eval_tree`, uses packaging's private `_markers`,
falls back to "undetermined"), unreadable files exit 1 instead of a traceback.
Third review: same-name requirements (pixi removes all by name) → manual; an undetermined root
marker blocks; `pixi lock --check` after `--apply` (exit 1 if it fails).

## Next steps

1. Cross-check on real work workspaces once they move to pixi (`UPROOT_CROSSCHECK`).
2. Open: `conda-pypi-map` is not read; `[dev]` to other packages.
3. Candidate v0.3: what-if via `pixi lock --dry-run --json --with-constraint "<pkg>>=<fixed>"`
   (the flag exists in pixi 0.86, also `--with-pypi-constraint`).
4. Launch plan phases 1–3 (team rollout, pixi upstream, PyPI/conda-forge) are in the Claude doc
   "pixi-uproot — план запуска"; license is not set until the employer agrees to open source.
