"""--apply against real pixi: the manifest content after `pixi remove`.

Opt-in, needs pixi on PATH and the network (pixi locks and re-solves conda-forge):

    UPROOT_REAL_PIXI=1 pytest tests/test_real_pixi.py
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

from pixi_uproot.cli import main

PIXI = shutil.which("pixi")
pytestmark = pytest.mark.skipif(
    PIXI is None or not os.environ.get("UPROOT_REAL_PIXI"),
    reason="set UPROOT_REAL_PIXI=1 and put pixi on PATH",
)


def host_platform() -> str:
    os_part = {"Darwin": "osx", "Linux": "linux", "Windows": "win"}[platform.system()]
    arch = {"arm64": "arm64", "aarch64": "aarch64", "x86_64": "64", "AMD64": "64"}[platform.machine()]
    return f"{os_part}-{arch}"


def project(tmp_path: Path, body: str) -> Path:
    m = tmp_path / "pyproject.toml"
    m.write_text(
        textwrap.dedent(f"""
        [project]
        name = "demo"
        version = "0.1"
        requires-python = ">=3.12"
        {textwrap.dedent(body).strip()}
        [tool.pixi.workspace]
        channels = ["conda-forge"]
        platforms = ["{host_platform()}"]
        [tool.pixi.dependencies]
        python = "3.12.*"
        """).replace("\n        ", "\n")
    )
    (tmp_path / "src" / "demo").mkdir(parents=True)
    (tmp_path / "src" / "demo" / "__init__.py").write_text("")
    subprocess.run([PIXI, "lock", "--manifest-path", str(m)], check=True, capture_output=True)
    return m


def lock_check(m: Path) -> int:
    return subprocess.run(
        [PIXI, "lock", "--check", "--manifest-path", str(m)], capture_output=True
    ).returncode


def test_namesakes_with_different_markers_block(tmp_path):
    m = project(
        tmp_path,
        """
        [project.optional-dependencies]
        test = ["six; sys_platform != 'win32'", "six; sys_platform == 'win32'"]
        [tool.pixi.environments]
        test = ["test"]
        """,
    )
    before = (m.read_bytes(), (tmp_path / "pixi.lock").read_bytes())
    assert main(["pypi:six", "--manifest-path", str(m), "--apply", "-y"]) == 6
    assert before == (m.read_bytes(), (tmp_path / "pixi.lock").read_bytes())


def test_inactive_declaration_survives(tmp_path):
    m = project(tmp_path, """dependencies = ["requests", "urllib3; sys_platform == 'nonexistent'"]""")
    assert main(["pypi:urllib3", "--manifest-path", str(m), "--apply", "-y"]) == 0
    text = m.read_text()
    assert "urllib3; sys_platform == 'nonexistent'" in text and '"requests"' not in text
    assert lock_check(m) == 0
