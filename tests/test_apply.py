"""v0.2 --apply against a fake `pixi` that logs its calls and swaps in a prepared lock file."""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import textwrap
from pathlib import Path

import pytest
from lockgen import conda, write_lock
from test_cli import SHARED, shared_envs, workspace

from pixi_uproot.cli import main

FAKE_PIXI = """\
#!{python}
import json, os, shutil, sys
args = sys.argv[1:]
with open(os.environ["FAKE_PIXI_LOG"], "a") as f:
    f.write(json.dumps(args) + "\\n")
if args[:2] == ["lock", "--check"]:
    print(os.environ.get("FAKE_PIXI_LOCK_CHECK_ERR", ""), file=sys.stderr)
    if os.path.exists(os.environ["FAKE_PIXI_LOG"] + ".n"):  # after a remove
        sys.exit(int(os.environ.get("FAKE_PIXI_LOCK_CHECK_AFTER", "0")))
    sys.exit(int(os.environ.get("FAKE_PIXI_LOCK_CHECK", "0")))
if args[0] == "remove":
    counter = os.environ["FAKE_PIXI_LOG"] + ".n"
    n = int(open(counter).read()) + 1 if os.path.exists(counter) else 1
    open(counter, "w").write(str(n))
    if os.environ.get("FAKE_PIXI_FAIL_AT") == str(n):
        print("boom", file=sys.stderr)
        sys.exit(1)
    manifest = args[args.index("--manifest-path") + 1]
    nxt = os.environ.get("FAKE_PIXI_NEXT_LOCK")
    if nxt:
        shutil.copy(nxt, os.path.join(os.path.dirname(manifest), "pixi.lock"))
    print("removed", file=sys.stderr)
"""


@pytest.fixture
def fake_pixi(tmp_path_factory, monkeypatch):
    bindir = tmp_path_factory.mktemp("bin")
    script = bindir / "fake_pixi.py"
    script.write_text(FAKE_PIXI.format(python=sys.executable))
    if os.name == "nt":
        (bindir / "pixi.cmd").write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        exe = bindir / "pixi"
        exe.write_text(script.read_text())
        exe.chmod(0o755)
    log = bindir / "log.jsonl"
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_PIXI_LOG", str(log))
    found = shutil.which("pixi")
    assert found is not None and Path(found).parent == bindir

    def calls() -> list[list[str]]:
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []

    return calls


def next_lock(tmp_path_factory, envs: dict) -> Path:
    return write_lock(tmp_path_factory.mktemp("next") / "pixi.lock", envs)


def without_libfoo() -> dict:
    envs = shared_envs()
    for env in ("dev", "prod"):
        envs[env]["linux-64"] = [
            p for p in envs[env]["linux-64"] if p["name"] not in ("libfoo", "adapter", "app")
        ]
    return envs


def apply_json(capsys, m: Path, *args: str) -> tuple[int, dict]:
    code = main([*args, "--manifest-path", str(m), "--apply", "-y", "--json"])
    out = capsys.readouterr().out
    return code, json.loads(out) if out else {}


def test_apply_ok(tmp_path, tmp_path_factory, capsys, monkeypatch, fake_pixi):
    m = workspace(tmp_path, SHARED, shared_envs())
    monkeypatch.setenv("FAKE_PIXI_NEXT_LOCK", str(next_lock(tmp_path_factory, without_libfoo())))
    code, doc = apply_json(capsys, m, "libfoo")
    assert code == 0
    calls = fake_pixi()
    assert calls[0][:2] == ["lock", "--check"]
    assert calls[1][:2] == ["remove", "--no-install"] and calls[1][-3:] == ["--feature", "common", "app"]
    diff = doc["apply"]["diff"]
    assert "conda:libfoo 1.2.3 h1a2b3c_0" in diff["pairs"]["dev/linux-64"]["removed"]
    assert diff["target_left"] == []
    assert doc["lock_checked"] is True


def test_apply_blocked_outside_filter(tmp_path, capsys, fake_pixi):
    m = workspace(tmp_path, SHARED, shared_envs())
    code, doc = apply_json(capsys, m, "libfoo", "-e", "dev", "-p", "linux-64")
    assert code == 6
    assert any("outside -e/-p" in r for r in doc["apply"]["blocked"])
    assert fake_pixi() == []


def test_apply_blocked_by_typo_and_ambiguity(tmp_path, capsys, fake_pixi):
    m = workspace(tmp_path, SHARED, shared_envs())
    code, doc = apply_json(capsys, m, "libfoo", "libfooo")
    assert code == 6
    assert any("libfooo" in r for r in doc["apply"]["blocked"])
    assert fake_pixi() == []


def test_apply_blocked_when_lock_outdated(tmp_path, capsys, monkeypatch, fake_pixi):
    m = workspace(tmp_path, SHARED, shared_envs())
    monkeypatch.setenv("FAKE_PIXI_LOCK_CHECK", "1")
    monkeypatch.setenv("FAKE_PIXI_LOCK_CHECK_ERR", "Error:   x lock file not up-to-date with the workspace")
    code, doc = apply_json(capsys, m, "libfoo")
    assert code == 6
    assert doc["apply"]["blocked"] == ["pixi.lock is not up to date with the manifest (pixi lock --check)"]
    assert [c[0] for c in fake_pixi()] == ["lock"]


def test_apply_blocked_when_lock_check_fails_offline(tmp_path, capsys, monkeypatch, fake_pixi):
    m = workspace(tmp_path, SHARED, shared_envs())
    monkeypatch.setenv("FAKE_PIXI_LOCK_CHECK", "1")
    monkeypatch.setenv(
        "FAKE_PIXI_LOCK_CHECK_ERR", "WARN x\n  ├─▶ tcp connect error\n  ╰─▶ Connection refused"
    )
    code, doc = apply_json(capsys, m, "libfoo")
    assert code == 6
    [reason] = doc["apply"]["blocked"]
    assert "without the network" in reason and "Connection refused" in reason


def test_apply_lock_check_keeps_pixi_error(tmp_path, capsys, monkeypatch, fake_pixi):
    m = workspace(tmp_path, SHARED, shared_envs())
    monkeypatch.setenv("FAKE_PIXI_LOCK_CHECK", "1")
    monkeypatch.setenv(
        "FAKE_PIXI_LOCK_CHECK_ERR", "Error: x feature 'nope' does not exist\n  at pixi.toml:12\na\nb"
    )
    code, doc = apply_json(capsys, m, "libfoo")
    [reason] = doc["apply"]["blocked"]
    assert "network" not in reason and "'nope'" in reason and "pixi.toml:12" in reason


THREE_ROOTS = """
[workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
[dependencies]
a = "*"
[feature.f.dependencies]
b = "*"
[feature.f.tasks]
run = "b"
[target.linux-64.dependencies]
c = "*"
[environments]
x = ["f"]
"""


def three_roots_envs() -> dict:
    pkgs = [conda(n, depends=["libfoo"]) for n in "abc"] + [conda("libfoo")]
    return {"default": {"linux-64": [pkgs[0], pkgs[2], pkgs[3]]}, "x": {"linux-64": pkgs}}


def test_apply_partial_failure(tmp_path, capsys, monkeypatch, fake_pixi):
    m = workspace(tmp_path, THREE_ROOTS, three_roots_envs())
    monkeypatch.setenv("FAKE_PIXI_FAIL_AT", "2")
    code, doc = apply_json(capsys, m, "libfoo")
    assert code == 1
    ex = doc["apply"]["execution"]
    assert [argv[-1] for argv in ex["done"]] == ["a"]
    assert ex["failed"][-1] == "b" and ex["failed_stderr"] == "boom"
    assert [argv[-1] for argv in ex["not_run"]] == ["c"]
    assert len([c for c in fake_pixi() if c[0] == "remove"]) == 2


def test_apply_residual(tmp_path, tmp_path_factory, capsys, monkeypatch, fake_pixi):
    m = workspace(tmp_path, SHARED, shared_envs())
    envs = without_libfoo()
    envs["prod"]["linux-64"].append(conda("libfoo", "1.2.4"))  # re-solve brought it back elsewhere
    monkeypatch.setenv("FAKE_PIXI_NEXT_LOCK", str(next_lock(tmp_path_factory, envs)))
    code, doc = apply_json(capsys, m, "libfoo")
    assert code == 5
    assert doc["apply"]["diff"]["target_left"] == ["prod/linux-64"]
    changed = doc["apply"]["diff"]["pairs"]["prod/linux-64"]["changed"]
    assert changed == ["conda:libfoo 1.2.3 h1a2b3c_0 -> 1.2.4 h0_0"]


def test_apply_declined(tmp_path, capsys, monkeypatch, fake_pixi):
    m = workspace(tmp_path, SHARED, shared_envs())
    monkeypatch.setattr(sys, "stdin", io.StringIO("n\n"))
    assert main(["libfoo", "--manifest-path", str(m), "--apply"]) == 4
    assert [c[0] for c in fake_pixi()] == ["lock"]


def test_apply_stale_inputs(tmp_path, capsys, monkeypatch, fake_pixi):
    m = workspace(tmp_path, SHARED, shared_envs())

    class EditWhileAsking(io.StringIO):
        def readline(self, *a):
            m.write_text(m.read_text() + "\n# edited\n")
            return "y\n"

    monkeypatch.setattr(sys, "stdin", EditWhileAsking())
    assert main(["libfoo", "--manifest-path", str(m), "--apply"]) == 6
    assert [c[0] for c in fake_pixi()] == ["lock"]


def test_apply_manifest_unreadable_before_writing(tmp_path, capsys, monkeypatch, fake_pixi):
    m = workspace(tmp_path, SHARED, shared_envs())
    ran = []
    real = Path.read_bytes

    def deny(self):
        if self == m:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    def lock_ok_then_deny(pixi, manifest):
        monkeypatch.setattr(Path, "read_bytes", deny)
        return True, ""

    monkeypatch.setattr("pixi_uproot.cli.lock_check", lock_ok_then_deny)
    monkeypatch.setattr("pixi_uproot.cli.run_commands", lambda *a: ran.append(a))
    assert main(["libfoo", "--manifest-path", str(m), "--apply", "-y"]) == 6
    assert ran == []


@pytest.mark.parametrize("which", ["pixi.toml", "pixi.lock"])
def test_apply_inputs_changed_during_lock_check(tmp_path, capsys, monkeypatch, fake_pixi, which):
    m = workspace(tmp_path, SHARED, shared_envs())
    ran = []

    def edit_then_ok(pixi, manifest):
        f = tmp_path / which
        f.write_text(f.read_text() + "\n# edited\n")
        return True, ""

    monkeypatch.setattr("pixi_uproot.cli.lock_check", edit_then_ok)
    monkeypatch.setattr("pixi_uproot.cli.run_commands", lambda *a: ran.append(a))
    assert main(["libfoo", "--manifest-path", str(m), "--apply", "-y"]) == 6
    assert ran == []


def test_json_apply_needs_yes(tmp_path, capsys):
    m = workspace(tmp_path, SHARED, shared_envs())
    assert main(["libfoo", "--manifest-path", str(m), "--apply", "--json"]) == 2


def test_apply_text_output(tmp_path, tmp_path_factory, capsys, monkeypatch, fake_pixi):
    m = workspace(tmp_path, textwrap.dedent(SHARED), shared_envs())
    monkeypatch.setenv("FAKE_PIXI_NEXT_LOCK", str(next_lock(tmp_path_factory, without_libfoo())))
    assert main(["libfoo", "--manifest-path", str(m), "--apply", "-y"]) == 0
    out = capsys.readouterr().out
    assert "ok      pixi remove --no-install" in out
    assert "    - conda:libfoo 1.2.3 h1a2b3c_0" in out
    assert "Target removed from every pair." in out


def test_diff_locks_reports_target_swap(tmp_path_factory):
    from pixi_uproot.analyze import Target
    from pixi_uproot.apply import diff_locks
    from pixi_uproot.lockgraph import LockData

    old = next_lock(tmp_path_factory, {"default": {"linux-64": [conda("d")]}})
    new = next_lock(tmp_path_factory, {"default": {"linux-64": [conda("z")]}})
    diff = diff_locks(LockData(old), LockData(new), [Target.parse("d"), Target.parse("z")])
    assert diff.target_left == ["default/linux-64"]
    assert diff.target_new == ["default/linux-64"]


def test_apply_fails_when_workspace_breaks_after_commands(
    tmp_path, tmp_path_factory, capsys, monkeypatch, fake_pixi
):
    m = workspace(tmp_path, SHARED, shared_envs())
    monkeypatch.setenv("FAKE_PIXI_NEXT_LOCK", str(next_lock(tmp_path_factory, without_libfoo())))
    monkeypatch.setenv("FAKE_PIXI_LOCK_CHECK_AFTER", "1")
    monkeypatch.setenv("FAKE_PIXI_LOCK_CHECK_ERR", "The feature 'test' is not defined in the manifest")
    code, doc = apply_json(capsys, m, "libfoo")
    assert code == 1
    assert doc["apply"]["after_check"] == {
        "ok": False,
        "error": "The feature 'test' is not defined in the manifest",
    }
    assert [c[:2] for c in fake_pixi()][-1] == ["lock", "--check"]


def test_apply_ok_reports_after_check(tmp_path, tmp_path_factory, capsys, monkeypatch, fake_pixi):
    m = workspace(tmp_path, SHARED, shared_envs())
    monkeypatch.setenv("FAKE_PIXI_NEXT_LOCK", str(next_lock(tmp_path_factory, without_libfoo())))
    code, doc = apply_json(capsys, m, "libfoo")
    assert code == 0 and doc["apply"]["after_check"]["ok"] is True
