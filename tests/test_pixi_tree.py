"""Cross-check of the conda part against `pixi tree --json --invert`.

Skipped when `pixi` is not on PATH. Point it at a real workspace with

    UPROOT_CROSSCHECK="/path/to/pixi.toml::openssl,zstd" pytest tests/test_pixi_tree.py

It compares, for every environment x platform of the lock file and every target, the set of
conda packages that depend on the target (the target included).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
from lockgen import write_lock

from pixi_uproot.cli import main

PIXI = shutil.which("pixi")
pytestmark = pytest.mark.skipif(PIXI is None, reason="pixi is not on PATH")


def pixi_tree_conda(manifest: Path, env: str, platform: str, name: str) -> set[str] | None:
    """Conda names in `pixi tree --invert` for one target; None if the target is not there."""
    cmd = [
        PIXI,
        "tree",
        "--json",
        "--invert",
        "--frozen",
        "--no-install",
        "--manifest-path",
        str(manifest),
        "-e",
        env,
        "-p",
        platform,
        f"^{re.escape(name)}$",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        if "no packages match" in proc.stderr:
            return None
        raise AssertionError(f"{' '.join(cmd)} failed:\n{proc.stderr}")
    found: set[str] = set()

    def walk(node: dict) -> None:
        if node.get("kind") == "conda":
            found.add(node["name"])
        for child in node.get("required_by", []):
            walk(child)

    # The pattern also matches a PyPI package of the same name; only a conda root counts.
    roots = [r for r in json.loads(proc.stdout) if r.get("kind") == "conda"]
    if not roots:
        return None
    for root in roots:
        walk(root)
    return found


def uproot_conda(manifest: Path, name: str, capsys) -> dict[tuple[str, str], set[str] | None]:
    assert main([f"conda:{name}", "--manifest-path", str(manifest), "--json", "--no-orphans"]) in (0, 3)
    out = capsys.readouterr().out
    doc = json.loads(out)
    return {
        (r["environment"], r["platform"]): (
            {a["name"] for a in r["affected"] if a["kind"] == "conda"} if r["found_targets"] else None
        )
        for r in doc["results"]
    }


def compare(manifest: Path, targets: list[str], capsys) -> None:
    mismatches = []
    for name in targets:
        ours = uproot_conda(manifest, name, capsys)
        for (env, plat), mine in sorted(ours.items()):
            theirs = pixi_tree_conda(manifest, env, plat, name)
            if mine != theirs:
                mismatches.append(
                    f"{name} {env}/{plat}: only uproot {sorted((mine or set()) - (theirs or set()))}, "
                    f"only pixi tree {sorted((theirs or set()) - (mine or set()))}"
                )
    assert not mismatches, "\n".join(mismatches)


def test_fixture_matches_pixi_tree(tmp_path, capsys):
    from lockgen import conda

    manifest = tmp_path / "pixi.toml"
    manifest.write_text(
        textwrap.dedent("""
        [workspace]
        channels = ["conda-forge"]
        platforms = ["linux-64", "osx-arm64"]
        [dependencies]
        app = "*"
        other = "*"
    """)
    )
    pkgs = [
        conda("app", depends=["adapter >=1"]),
        conda("adapter", depends=["libfoo"]),
        conda("other", depends=["libfoo", "__glibc >=2.17"]),
        conda("libfoo"),
    ]
    write_lock(tmp_path / "pixi.lock", {"default": {"linux-64": pkgs, "osx-arm64": pkgs[:2]}})
    compare(manifest, ["libfoo", "adapter"], capsys)


@pytest.mark.skipif("UPROOT_CROSSCHECK" not in os.environ, reason="UPROOT_CROSSCHECK not set")
def test_real_workspace_matches_pixi_tree(capsys):
    path, _, names = os.environ["UPROOT_CROSSCHECK"].partition("::")
    compare(Path(path).resolve(), [n for n in names.split(",") if n], capsys)
