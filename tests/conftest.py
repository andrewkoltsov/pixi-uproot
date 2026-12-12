import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import pytest


@pytest.fixture(autouse=True)
def _outside_pixi_run(monkeypatch):
    """`pixi run` exports PIXI_IN_SHELL and PIXI_PROJECT_MANIFEST, which the CLI honours like pixi
    does; tests that rely on finding the manifest from the cwd must not see them."""
    for var in ("PIXI_IN_SHELL", "PIXI_PROJECT_MANIFEST", "PIXI_WORKSPACE_MANIFEST"):
        monkeypatch.delenv(var, raising=False)
