# Changelog

## 0.2.0 (unreleased)

- `--apply` / `-y`: run the plan through `pixi remove`, with blockers, `pixi lock --check`,
  input hashes, confirmation, and a lock file diff over all pairs. Experimental.
- Conda source packages (`conda_source`) and the workspace's own `{ path = "." }` package.

## 0.1.0

- Read-only analysis: targets, dependents, root declarations with paths, orphans, diagnostics.
- Text and JSON (`schema_version: 1`) output.
- Preview of `pixi remove` commands with their full environment × platform scope.
- Manifests of current pixi: TOML 1.1, dependencies inline in `[environments.<env>]`, `[dev]` with
  `[package]` dependencies, `"if(...)"` tables.
- Cross-check test against `pixi tree --json --invert`; dev `pixi.toml`; rattler-build recipe.
