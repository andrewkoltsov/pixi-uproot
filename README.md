# pixi-uproot

`pixi uproot <package>` shows what pulls a package into a pixi workspace and what removing it would touch.
It is meant for CVEs in transitive dependencies: for every environment × platform you see the
installed version, the manifest declarations that lead to it, the path from each, which packages
would be orphaned, and the `pixi remove` commands with their full scope.

Without `--apply` it is read-only and offline: it reads `pixi.toml` (or `pyproject.toml`) and
`pixi.lock` and never runs pixi or touches the network. `--apply` (v0.2) runs the proposed
`pixi remove` commands and diffs the lock file.

## Install

From a checkout, any of:

```bash
uv tool install .            # or: pipx install .
pixi run build && pixi global install --channel "$PWD/output" --channel conda-forge pixi-uproot
```

The channel path must be absolute: `pixi global` resolves a relative one against
`~/.pixi/manifests`.

Then `pixi uproot --help`: pixi runs any `pixi-<name>` found on PATH as `pixi <name>`.

## Usage

```bash
pixi uproot libfoo                      # all environments and platforms
pixi uproot conda:libfoo -e dev -p linux-64
pixi uproot pypi:urllib3 --json         # one JSON document on stdout
```

`TARGET` is a package name, optionally prefixed with `conda:` or `pypi:`. Conda names match exactly
(lower case); PyPI names are normalized per PEP 503.

`-e/-p` choose where targets are searched. The proposed commands always show every
environment × platform they would change; pairs outside the filter are marked `OUTSIDE FILTER`.

Exit codes: `0` report built (or applied, target gone), `1` manifest or lock file missing or
unreadable, or a pixi command failed, `2` bad arguments or unknown `-e/-p`, `3` no target found
anywhere, `4` confirmation declined, `5` commands ran but a target is still in the lock file,
`6` writing blocked.

## --apply

```bash
pixi uproot conda:libfoo --apply          # asks [y/N]
pixi uproot conda:libfoo --apply -y --json
```

Nothing is written unless all of these hold: no blocking diagnostics, the commands stay within
`-e/-p`, every target was found and has a `conda:`/`pypi:` prefix where the name is ambiguous, no
declaration needs manual changes, and `pixi lock --check` passes (offline if the lock satisfies
the manifest; otherwise pixi re-solves, which needs the network). Uncommitted changes to the
manifest or lock file give a warning. The manifest and lock file are hashed before they are read
and checked again after confirmation.

Commands run one by one without a shell; pixi's output goes to stderr. If one fails, the rest are
skipped and the report lists what ran (no rollback; run again to get a fresh plan). Afterwards the
new lock file is compared with the old one over every environment × platform: removed, added and
changed packages, pairs that disappeared, and where a target is still present or newly appeared.
Finally `pixi lock --check` runs again; if the workspace no longer passes it, the exit code is 1.

## Example

```
dev/linux-64, prod/linux-64
Target   conda:libfoo 1.2.3 h1a2b3c_0

Roots and paths
  [feature.common.dependencies] app
    app 4.1 → adapter 2.0 → libfoo 1.2.3

Target and its dependents (3): adapter 2.0, app 4.1, libfoo 1.2.3
Orphaned (1): libqux 0.3.1

Target not found: default/linux-64, default/osx-arm64, dev/osx-arm64, prod/osx-arm64

Commands (preview, not executed)
  pixi remove --no-install --manifest-path /work/pixi.toml --feature common app
    scope: dev/linux-64 (target), dev/osx-arm64 (no target), prod/linux-64 (target), prod/osx-arm64 (no target)
--no-install leaves local environments out of sync with pixi.lock.

Built from pixi.lock without re-solving. The actual result is known only from the lock file after running the commands.
```

## How it works

Per environment × platform:

```
affected  = reachable(reverse(G), T)        # targets and everything depending on them
before    = reachable(G, R)                  # R = active manifest declarations
after     = reachable(G − affected, R − affected)
orphans   = (before − after) − affected
roots_hit = R ∩ affected
```

- Conda edges: dependency names parsed with rattler's `MatchSpec`; virtual packages (`__*`) skipped.
- PyPI edges: `requires_dist` with extras propagated to a fixed point; markers evaluated against the
  pair (python version from the conda `python` package, OS/arch from the platform), not the host.
- PyPI → conda: by the conda record's `purls` first, by name otherwise (diagnostic `pypi_conda_by_name`).
- Anything ambiguous goes into `diagnostics`, marked `blocks_apply` when it could change which
  declarations to remove.

## Manifest coverage

| Where the dependency is declared | Analysis | Command preview |
| --- | --- | --- |
| `[dependencies]`, `[pypi-dependencies]` | yes | `pixi remove [--pypi]` |
| `[feature.<f>.…]` | yes | `--feature <f>`; manual if the plan removes every dependency of a feature that environments use and that has nothing else, such as tasks (pixi would drop the feature and leave the environments broken); the same for `project.optional-dependencies` groups |
| `[environments.<env>.…]` (inline in the environment) | yes | `--environment <env>`; manual if it is the last inline dependency of an environment that has nothing else (pixi would drop the environment) |
| `[target.<platform>.…]` | yes | `--platform <platform>` |
| `[target.linux/osx/win/unix.…]`, `"if(…)"` tables | yes | manual |
| `[host-dependencies]`, `[build-dependencies]` | yes | `--host` / `--build` (not in `pixi remove --help`, checked on pixi 0.86); manual inside an environment, since pixi rejects them with `--environment` |
| `[dev]` pointing at this manifest's `[package]` | its build/host/run dependencies | manual |
| `[dev]` pointing at another package | no, diagnostic | — |
| `{ path = "." }` (the workspace's own package, e.g. editable) | yes | manual: change the package's own dependencies |
| conda source packages (`conda_source` in lock v7) | yes, depends read from the lock text | as declared |
| `project.dependencies`, `project.optional-dependencies` | yes, environment markers evaluated per pair | `--pypi [--feature <group>]`; manual if the same name appears again in the list and not every entry is being removed, since `pixi remove` drops them all |
| `[dependency-groups]` | yes | manual: `pixi remove` ignores the `default` group, leaves emptied groups referenced, and `include-group` widens the scope |
| `conda-pypi-map` | not read: PyPI → conda without purls is matched by name | — |

Compilers that a pixi-build backend adds from `[package.build.config] compilers` are not in the
manifest; they show up in `unreachable_baseline` (informational, does not block).

## Checked on real workspaces

Run on the committed lock files (v7) of prefix-dev/pixi, prefix-dev/rattler-build,
pavelzw/pixi-install-to-prefix, conda/rattler (and its py-rattler), Quantco/glum,
Quantco/dataframely and Quantco/metalearners: 10–70 environment × platform pairs, 0.15–0.5 s per
run, no blocking diagnostics.

With pixi 0.86 (`tests/test_pixi_tree.py`): the conda part matches `pixi tree --json --invert` on
prefix-dev/pixi, prefix-dev/rattler-build, Quantco/glum and Quantco/dataframely for openssl, zstd,
libexpat, libcurl, urllib3, libxml2, libsqlite, libzlib, python, certifi, requests, numpy and
setuptools in every environment × platform. The generated `pixi remove` flags (`--environment`,
`--platform`, `--pypi --feature` for pixi tables and `project.*`,
`--host`/`--build`) were run on throwaway workspaces and edit exactly the table the plan names;
`--apply` was run there and on a clone of glum, where the lock diff matched the predicted
dependents and orphans.

## Development

```bash
pixi run test     # or: pip install -e . pytest ruff && pytest
pixi run lint
```

Test lock files are generated by `tests/lockgen.py` (format v6, read by py-rattler like any lock
written by pixi), so tests need no pixi or network.

`tests/test_pixi_tree.py` compares the conda part with `pixi tree --json --invert` and runs only when
`pixi` is on PATH. To check a real workspace:

```bash
UPROOT_CROSSCHECK="/path/to/pixi.toml::openssl,zstd" pytest tests/test_pixi_tree.py
```

## Decisions on the open questions of the spec

The spec (in Russian) is in [docs/spec.md](docs/spec.md).

- py-rattler 0.30 reads lock files v6 and v7 the same (`test_lock_v6_and_v7_same_result`).
- py-rattler records have no `purls` attribute, but `RepoDataRecord.to_json()` includes them.
- pixi manifests use TOML 1.1 (multi-line inline tables), which `tomllib` up to Python 3.13 rejects,
  hence the `tomli>=2.4` dependency.
- The manifest is found the way pixi finds it: `--manifest-path`, then `$PIXI_PROJECT_MANIFEST` inside
  `pixi shell`/`pixi run`, then upward from the current directory (`pixi.toml`, then `pyproject.toml`
  with `[tool.pixi]`).
