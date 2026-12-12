"""End-to-end: manifest + generated pixi.lock -> CLI output."""

from __future__ import annotations

import hashlib
import json
import socket
import textwrap
from pathlib import Path

import pytest
from lockgen import conda, pypi, write_lock
from rattler import LockFile

from pixi_uproot.cli import main

PY = conda("python", "3.12.4")


def workspace(tmp_path: Path, manifest: str, envs: dict, name: str = "pixi.toml") -> Path:
    m = tmp_path / name
    m.write_text(textwrap.dedent(manifest), encoding="utf-8")
    write_lock(tmp_path / "pixi.lock", envs)
    return m


def run_json(capsys, manifest: Path, *args: str) -> tuple[int, dict]:
    code = main([*args, "--manifest-path", str(manifest), "--json"])
    out = capsys.readouterr().out
    return code, json.loads(out) if out else {}


def pair(doc: dict, env: str, plat: str) -> dict:
    return next(r for r in doc["results"] if r["environment"] == env and r["platform"] == plat)


SHARED = """
[workspace]
channels = ["conda-forge"]
platforms = ["linux-64", "osx-arm64"]

[dependencies]
python = "3.12.*"

[feature.common.dependencies]
app = "*"

[feature.common.tasks]
serve = "app"

[feature.prodf.dependencies]
gunicorn = "*"

[environments]
dev = ["common"]
prod = ["common", "prodf"]
"""


def shared_envs() -> dict:
    linux = [
        PY,
        conda("app", "4.1", depends=["adapter"]),
        conda("adapter", "2.0", depends=["libfoo"]),
        conda("libfoo", "1.2.3", "h1a2b3c_0"),
        conda("libqux", "0.3.1"),
    ]
    linux[1]["depends"].append("libqux")
    osx = [PY, conda("app", "4.1")]
    return {
        "default": {"linux-64": [PY], "osx-arm64": [PY]},
        "dev": {"linux-64": linux, "osx-arm64": osx},
        "prod": {"linux-64": [*linux, conda("gunicorn")], "osx-arm64": [*osx, conda("gunicorn")]},
    }


def test_shared_feature_filter(tmp_path, capsys):
    m = workspace(tmp_path, SHARED, shared_envs())
    code, doc = run_json(capsys, m, "libfoo", "-e", "dev", "-p", "linux-64")
    assert code == 0
    assert [(r["environment"], r["platform"]) for r in doc["results"]] == [("dev", "linux-64")]
    r = doc["results"][0]
    assert {a["name"] for a in r["affected"]} == {"app", "adapter", "libfoo"}
    assert r["roots_hit"][0]["paths"] == [["conda:app", "conda:adapter", "conda:libfoo"]]
    assert {o["name"] for o in r["orphans"]} == {"libqux"}

    plan = doc["plan"]
    assert plan["exceeds_filter"] is True
    [cmd] = plan["commands"]
    assert cmd["argv"][-3:] == ["--feature", "common", "app"]
    assert "--no-install" in cmd["argv"]
    scope = {s["pair"]: s for s in cmd["scope"]}
    assert set(scope) == {"dev/linux-64", "dev/osx-arm64", "prod/linux-64", "prod/osx-arm64"}
    assert scope["dev/linux-64"]["in_filter"] and scope["dev/linux-64"]["has_target"]
    assert not scope["prod/osx-arm64"]["in_filter"] and not scope["prod/osx-arm64"]["has_target"]


def test_text_groups_identical_pairs(tmp_path, capsys):
    m = workspace(tmp_path, SHARED, shared_envs())
    assert main(["libfoo", "--manifest-path", str(m)]) == 0
    out = capsys.readouterr().out
    assert "dev/linux-64, prod/linux-64" in out
    assert "app 4.1 → adapter 2.0 → libfoo 1.2.3" in out
    assert "Target not found: default/linux-64, default/osx-arm64, dev/osx-arm64, prod/osx-arm64" in out
    assert "OUTSIDE FILTER" not in out  # no filter given


def test_features_no_default_feature(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [dependencies]
    libfoo = "*"
    [feature.min.dependencies]
    tool = "*"
    [environments]
    min = {features = ["min"], no-default-feature = true}
    """
    envs = {
        "default": {"linux-64": [conda("libfoo")]},
        "min": {"linux-64": [conda("tool", depends=["libfoo"]), conda("libfoo")]},
    }
    m = workspace(tmp_path, manifest, envs)
    code, doc = run_json(capsys, m, "libfoo")
    assert code == 0
    assert [h["node"]["name"] for h in pair(doc, "min", "linux-64")["roots_hit"]] == ["tool"]
    assert [h["node"]["name"] for h in pair(doc, "default", "linux-64")["roots_hit"]] == ["libfoo"]


def test_target_platform(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64", "osx-arm64"]
    [target.linux-64.dependencies]
    libfoo = "*"
    """
    envs = {"default": {"linux-64": [conda("libfoo")], "osx-arm64": [conda("other")]}}
    m = workspace(tmp_path, manifest, envs)
    code, doc = run_json(capsys, m, "libfoo")
    assert code == 0
    assert pair(doc, "default", "osx-arm64")["missing_targets"] == ["libfoo"]
    [cmd] = doc["plan"]["commands"]
    assert cmd["argv"][-3:] == ["--platform", "linux-64", "libfoo"]


def test_target_selector_is_manual(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [target.unix.dependencies]
    app = "*"
    """
    envs = {"default": {"linux-64": [conda("app", depends=["libfoo"]), conda("libfoo")]}}
    m = workspace(tmp_path, manifest, envs)
    code, doc = run_json(capsys, m, "libfoo")
    assert code == 0
    assert doc["plan"]["commands"] == []
    assert doc["plan"]["manual"][0]["declaration"]["target_selector"] == "unix"


@pytest.mark.parametrize("early,late", [("aaa", "zzz"), ("zzz", "aaa")])
def test_extras_late(tmp_path, capsys, early, late):
    # `early` needs plain b; `late` needs b[fast]; b[fast] needs d. Order must not matter.
    manifest = f"""
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [pypi-dependencies]
    {early} = "*"
    {late} = "*"
    """
    pkgs = [
        PY,
        pypi(early, requires=["b"]),
        pypi(late, requires=["b[fast]"]),
        pypi("b", requires=['d ; extra == "fast"']),
        pypi("d"),
    ]
    m = workspace(tmp_path, manifest, {"default": {"linux-64": pkgs}})
    code, doc = run_json(capsys, m, "pypi:d")
    assert code == 0
    r = doc["results"][0]
    assert {a["name"] for a in r["affected"]} == {early, late, "b", "d"}


def test_foreign_platform_markers(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["win-64", "linux-64"]
    [pypi-dependencies]
    cli = "*"
    """
    reqs = ['colorama ; sys_platform == "win32"', 'pywin32 ; platform_system == "Windows"']
    envs = {
        "default": {
            "win-64": [PY, pypi("cli", requires=reqs), pypi("colorama"), pypi("pywin32")],
            "linux-64": [PY, pypi("cli", requires=reqs), pypi("colorama")],
        }
    }
    m = workspace(tmp_path, manifest, envs)
    code, doc = run_json(capsys, m, "colorama")
    win = pair(doc, "default", "win-64")
    assert [h["node"]["name"] for h in win["roots_hit"]] == ["cli"]
    lin = pair(doc, "default", "linux-64")
    # On linux the marker is false: colorama is in the lock but nothing leads to it.
    assert lin["roots_hit"] == []
    assert "target_unreachable" in {d["code"] for d in lin["diagnostics"]}


def test_marker_undetermined_without_python(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [pypi-dependencies]
    cli = "*"
    """
    envs = {"default": {"linux-64": [pypi("cli", requires=['x ; python_version >= "3.8"']), pypi("x")]}}
    m = workspace(tmp_path, manifest, envs)
    code, doc = run_json(capsys, m, "x")
    diags = doc["results"][0]["diagnostics"]
    assert [d["code"] for d in diags] == ["marker_undetermined"]
    assert diags[0]["blocks_apply"] is True


def test_marker_on_unknown_platform_release(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [pypi-dependencies]
    a = "*"
    b = "*"
    """
    pkgs = [
        PY,
        pypi(
            "a",
            requires=[
                'd ; platform_release == "6.8.0"',
                'e ; platform_release >= "0" and sys_platform == "win32"',
            ],
        ),
        pypi("b", requires=["d"]),
        pypi("d"),
        pypi("e"),
    ]
    m = workspace(tmp_path, manifest, {"default": {"linux-64": pkgs}})
    code, doc = run_json(capsys, m, "pypi:d")
    r = doc["results"][0]
    assert sorted(h["node"]["name"] for h in r["roots_hit"]) == ["a", "b"]
    assert "marker_undetermined" in [d["code"] for d in r["diagnostics"]]
    assert doc["plan"]["apply_blockers"]
    code, doc = run_json(capsys, m, "pypi:e")  # sys_platform decides: not on linux
    assert doc["results"][0]["roots_hit"] == []


def test_pypi_conda(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [pypi-dependencies]
    myapp = "*"
    """
    pkgs = [
        PY,
        conda("pytorch", purls=["pkg:pypi/torch?source=hash-mapping"]),
        conda("requests"),
        pypi("myapp", requires=["torch", "requests"]),
    ]
    m = workspace(tmp_path, manifest, {"default": {"linux-64": pkgs}})
    code, doc = run_json(capsys, m, "pytorch")
    assert [h["node"]["name"] for h in doc["results"][0]["roots_hit"]] == ["myapp"]
    diags = [d for d in doc["results"][0]["diagnostics"] if d["code"] != "unreachable_baseline"]
    # torch -> pytorch goes via purl: no diagnostic. requests matched by name is off the path.
    assert [d["source"] for d in diags] == ["pypi:myapp -> conda:requests"]
    assert diags[0]["blocks_apply"] is False

    code, doc = run_json(capsys, m, "conda:requests")
    diags = [d for d in doc["results"][0]["diagnostics"] if d["code"] != "unreachable_baseline"]
    assert [d["code"] for d in diags] == ["pypi_conda_by_name"]
    assert diags[0]["blocks_apply"] is True


def test_multi_target(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64", "osx-arm64"]
    [dependencies]
    a = "*"
    b = "*"
    """
    envs = {
        "default": {
            "linux-64": [conda("a", depends=["x"]), conda("b", depends=["y"]), conda("x"), conda("y")],
            "osx-arm64": [conda("a", depends=["x"]), conda("b"), conda("x")],
        }
    }
    m = workspace(tmp_path, manifest, envs)
    code, doc = run_json(capsys, m, "x", "y")
    lin, osx = pair(doc, "default", "linux-64"), pair(doc, "default", "osx-arm64")
    assert lin["missing_targets"] == [] and osx["missing_targets"] == ["y"]
    paths = {h["node"]["name"]: h["paths"] for h in lin["roots_hit"]}
    assert paths == {"a": [["conda:a", "conda:x"]], "b": [["conda:b", "conda:y"]]}


def test_ambiguous_name(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [dependencies]
    foo = "*"
    [pypi-dependencies]
    bar = "*"
    """
    pkgs = [PY, conda("foo"), pypi("bar", requires=["foo"]), pypi("foo")]
    m = workspace(tmp_path, manifest, {"default": {"linux-64": pkgs}})
    code, doc = run_json(capsys, m, "foo")
    assert code == 0
    assert any("conda: or pypi:" in w for w in doc["warnings"])
    assert {t["kind"] for t in doc["results"][0]["found_targets"]} == {"conda", "pypi"}


def test_pyproject(tmp_path, capsys):
    manifest = """
    [project]
    name = "demo"
    version = "0.1"
    dependencies = ["Requests>=2"]
    [project.optional-dependencies]
    test = ["pytest"]
    [tool.pixi.feature.test.tasks]
    t = "pytest"
    [tool.pixi.workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [tool.pixi.environments]
    test = ["test"]
    """
    pkgs = [
        PY,
        pypi("requests", requires=["urllib3"]),
        pypi("urllib3"),
        pypi("pytest", requires=["pluggy"]),
        pypi("pluggy"),
    ]
    envs = {"default": {"linux-64": pkgs[:3]}, "test": {"linux-64": pkgs}}
    m = workspace(tmp_path, manifest, envs, name="pyproject.toml")
    code, doc = run_json(capsys, m, "urllib3")
    hit = pair(doc, "default", "linux-64")["roots_hit"][0]
    assert hit["declarations"][0]["toml_path"] == "project.dependencies[0]"
    code, doc = run_json(capsys, m, "pluggy")
    [cmd] = doc["plan"]["commands"]
    assert cmd["argv"][-4:] == ["--pypi", "--feature", "test", "pytest"]


def test_lock_v6_and_v7_same_result(tmp_path, capsys):
    m = workspace(tmp_path, SHARED, shared_envs())
    _, v6 = run_json(capsys, m, "libfoo")
    lock = tmp_path / "pixi.lock"
    LockFile.from_path(lock).to_path(lock)
    assert lock.read_text().startswith("version: 7")
    _, v7 = run_json(capsys, m, "libfoo")
    assert v6 == v7


def test_offline_and_read_only(tmp_path, capsys, monkeypatch):
    m = workspace(tmp_path, SHARED, shared_envs())
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}

    def no_network(*a, **kw):
        raise AssertionError("network access")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr("subprocess.run", no_network)
    monkeypatch.setattr("subprocess.Popen", no_network)
    code, _ = run_json(capsys, m, "libfoo")
    assert code == 0
    after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}
    assert before == after


def test_exit_codes(tmp_path, tmp_path_factory, capsys, monkeypatch):
    m = workspace(tmp_path, SHARED, shared_envs())
    assert main(["nothing-like-this", "--manifest-path", str(m)]) == 3
    assert main(["libfoo", "-e", "nope", "--manifest-path", str(m)]) == 2
    with pytest.raises(SystemExit) as e:
        main([])
    assert e.value.code == 2
    monkeypatch.chdir(tmp_path_factory.mktemp("empty"))
    assert main(["libfoo"]) == 1


def test_manifest_found_from_subdirectory(tmp_path, capsys, monkeypatch):
    workspace(tmp_path, SHARED, shared_envs())
    sub = tmp_path / "src" / "deep"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    assert main(["libfoo", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["manifest"] == str(tmp_path / "pixi.toml")


def test_environment_inline_dependencies(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [dependencies]
    base = "*"
    [environments.docs]
    no-default-feature = true
    [environments.docs.dependencies]
    mkdocs = "*"
    [environments.docs.target.linux-64.pypi-dependencies]
    mike = "*"
    """
    envs = {
        "default": {"linux-64": [conda("base", depends=["openssl"]), conda("openssl")]},
        "docs": {
            "linux-64": [
                PY,
                conda("mkdocs", depends=["openssl"]),
                conda("openssl"),
                pypi("mike", requires=["jinja2"]),
                pypi("jinja2"),
            ]
        },
    }
    m = workspace(tmp_path, manifest, envs)
    code, doc = run_json(capsys, m, "openssl")
    docs = pair(doc, "docs", "linux-64")
    assert [h["node"]["name"] for h in docs["roots_hit"]] == ["mkdocs"]
    assert docs["roots_hit"][0]["declarations"][0]["environment"] == "docs"
    argvs = sorted(c["argv"][5:] for c in doc["plan"]["commands"])
    assert argvs == [["--environment", "docs", "mkdocs"], ["base"]]
    scope = {c["argv"][-1]: [s["pair"] for s in c["scope"]] for c in doc["plan"]["commands"]}
    assert scope == {"mkdocs": ["docs/linux-64"], "base": ["default/linux-64"]}

    code, doc = run_json(capsys, m, "jinja2")
    [cmd] = doc["plan"]["commands"]
    assert cmd["argv"][5:] == ["--pypi", "--environment", "docs", "--platform", "linux-64", "mike"]


def test_host_and_build_tables(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [dependencies]
    zlib = "*"
    [host-dependencies]
    zlib = "*"
    [feature.tools.build-dependencies]
    cmake = "*"
    [feature.tools.tasks]
    configure = "cmake ."
    [target.linux-64.build-dependencies]
    ninja = "*"
    [environments]
    tools = ["tools"]
    """
    pkgs = [conda("zlib"), conda("cmake", depends=["zlib"]), conda("ninja", depends=["zlib"])]
    envs = {"default": {"linux-64": [pkgs[0], pkgs[2]]}, "tools": {"linux-64": pkgs}}
    m = workspace(tmp_path, manifest, envs)
    code, doc = run_json(capsys, m, "zlib")
    assert doc["plan"]["manual"] == []
    argvs = sorted(c["argv"][5:] for c in doc["plan"]["commands"])
    assert argvs == [
        ["--build", "--feature", "tools", "cmake"],
        ["--build", "--platform", "linux-64", "ninja"],
        ["--host", "zlib"],
        ["zlib"],
    ]


def test_same_pypi_name_in_two_tables_is_manual(tmp_path, capsys):
    manifest = """
    [project]
    name = "demo"
    version = "0.1"
    dependencies = ["requests"]
    [tool.pixi.workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [tool.pixi.pypi-dependencies]
    requests = "*"
    """
    envs = {"default": {"linux-64": [PY, pypi("requests", requires=["urllib3"]), pypi("urllib3")]}}
    m = workspace(tmp_path, manifest, envs, name="pyproject.toml")
    code, doc = run_json(capsys, m, "urllib3")
    assert doc["plan"]["commands"] == []
    reasons = [x["reason"] for x in doc["plan"]["manual"]]
    assert len(reasons) == 2 and all("several tables" in r for r in reasons)


def test_dev_package_and_if_conditions(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64", "osx-arm64"]
    [feature.compilers.dev]
    mytool = { path = "." }
    [environments]
    dev = ["compilers"]
    [package]
    name = "mytool"
    [package.build-dependencies]
    cmake = "*"
    [package.build-dependencies."if(linux)"]
    clang = "*"
    [dependencies."if(osx)"]
    ninja = "*"
    """
    envs = {
        "default": {
            "linux-64": [conda("zlib")],
            "osx-arm64": [conda("ninja", depends=["zlib"]), conda("zlib")],
        },
        "dev": {
            "linux-64": [conda("cmake", depends=["zlib"]), conda("clang", depends=["zlib"]), conda("zlib")],
            "osx-arm64": [conda("cmake", depends=["zlib"]), conda("ninja", depends=["zlib"]), conda("zlib")],
        },
    }
    m = workspace(tmp_path, manifest, envs)
    code, doc = run_json(capsys, m, "zlib")
    roots = {
        r["platform"] + "/" + r["environment"]: sorted(h["node"]["name"] for h in r["roots_hit"])
        for r in doc["results"]
    }
    assert roots == {
        "linux-64/default": [],
        "osx-arm64/default": ["ninja"],
        "linux-64/dev": ["clang", "cmake"],
        "osx-arm64/dev": ["cmake", "ninja"],
    }
    codes = {d["code"] for r in doc["results"] for d in r["diagnostics"]}
    assert "unsupported_manifest_construct" not in codes
    assert doc["plan"]["commands"] == []
    manual = sorted(x["declaration"]["toml_path"] for x in doc["plan"]["manual"])
    assert manual == [
        'dependencies."if(osx)".ninja',
        'package.build-dependencies."if(linux)".clang',
        "package.build-dependencies.cmake",
    ]


def test_manifest_from_pixi_shell_env(tmp_path, tmp_path_factory, capsys, monkeypatch):
    m = workspace(tmp_path, SHARED, shared_envs())
    monkeypatch.chdir(tmp_path_factory.mktemp("elsewhere"))
    monkeypatch.setenv("PIXI_IN_SHELL", "1")
    monkeypatch.setenv("PIXI_PROJECT_MANIFEST", str(m))
    assert main(["libfoo", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["manifest"] == str(m)


def test_conda_source_package(tmp_path, capsys):
    # py-rattler 0.30 exposes no depends for source packages; they are read from the lock text.
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [dependencies]
    mylib = { path = "./mylib" }
    """
    m = workspace(tmp_path, manifest, {"default": {"linux-64": [conda("libfoo"), PY]}})
    lock = tmp_path / "pixi.lock"
    LockFile.from_path(lock).to_path(lock)  # v7: source packages are `conda_source` entries
    text = lock.read_text()
    text = text.replace(
        "      linux-64:\n", "      linux-64:\n      - conda_source: mylib[0a1b2c3d] @ ./mylib\n", 1
    )
    text = text.replace(
        "packages:\n- ",
        "packages:\n- conda_source: mylib[0a1b2c3d] @ ./mylib\n  variants:\n    target_platform: linux-64\n"
        '  depends:\n  - libfoo >=1\n  - "python >=3.10"\n  license: MIT\n- ',
        1,
    )
    lock.write_text(text)
    code, doc = run_json(capsys, m, "libfoo")
    r = doc["results"][0]
    assert r["roots_hit"][0]["paths"] == [["conda:mylib", "conda:libfoo"]]
    assert {o["name"] for o in r["orphans"]} == {"python"}
    assert doc["plan"]["commands"][0]["argv"][-1] == "mylib"


def test_own_editable_package_is_not_removed(tmp_path, capsys):
    manifest = """
    [project]
    name = "demo"
    version = "0.1.0"
    dependencies = ["requests>=2"]
    [tool.pixi.workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [tool.pixi.pypi-dependencies]
    demo = { path = ".", editable = true }
    """
    pkgs = [
        PY,
        pypi("requests", requires=["urllib3"]),
        pypi("urllib3"),
        pypi("demo", requires=["requests>=2"]),
    ]
    m = workspace(tmp_path, manifest, {"default": {"linux-64": pkgs}}, name="pyproject.toml")
    lock = tmp_path / "pixi.lock"
    lock.write_text(
        lock.read_text().replace("https://files.pythonhosted.org/packages/xx/demo-1.0-py3-none-any.whl", "./")
    )
    code, doc = run_json(capsys, m, "urllib3")
    assert {h["node"]["name"] for h in doc["results"][0]["roots_hit"]} == {"demo", "requests"}
    [cmd] = doc["plan"]["commands"]
    assert cmd["argv"][-2:] == ["--pypi", "requests"]
    assert [x["declaration"]["toml_path"] for x in doc["plan"]["manual"]] == [
        "tool.pixi.pypi-dependencies.demo"
    ]


def test_emptying_inline_only_environment_is_manual(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [environments.solo.dependencies]
    app = "*"
    [environments.kept]
    features = []
    [environments.kept.dependencies]
    app = "*"
    """
    pkgs = [conda("app", depends=["libfoo"]), conda("libfoo")]
    envs = {"default": {"linux-64": []}, "solo": {"linux-64": pkgs}, "kept": {"linux-64": pkgs}}
    m = workspace(tmp_path, manifest, envs)
    code, doc = run_json(capsys, m, "libfoo")
    [cmd] = doc["plan"]["commands"]
    assert cmd["argv"][5:] == ["--environment", "kept", "app"]
    [item] = doc["plan"]["manual"]
    assert item["declaration"]["environment"] == "solo" and "drop the environment" in item["reason"]


@pytest.mark.parametrize(
    "manifest",
    [
        """
        [project]
        name = "demo"
        version = "0.1"
        [project.optional-dependencies]
        test = ["six"]
        [tool.pixi.workspace]
        channels = ["conda-forge"]
        platforms = ["linux-64"]
        [tool.pixi.environments]
        test = ["test"]
        """,
        """
        [project]
        name = "demo"
        version = "0.1"
        [tool.pixi.workspace]
        channels = ["conda-forge"]
        platforms = ["linux-64"]
        [tool.pixi.feature.test.pypi-dependencies]
        six = "*"
        [tool.pixi.environments]
        test = ["test"]
        """,
    ],
)
def test_emptying_a_used_feature_is_manual(tmp_path, capsys, manifest):
    envs = {"default": {"linux-64": [PY]}, "test": {"linux-64": [PY, pypi("six")]}}
    m = workspace(tmp_path, manifest, envs, name="pyproject.toml")
    code, doc = run_json(capsys, m, "six")
    assert doc["plan"]["commands"] == []
    [item] = doc["plan"]["manual"]
    assert "feature test" in item["reason"]
    assert main(["six", "--manifest-path", str(m), "--apply", "-y"]) == 6


def test_emptying_a_feature_across_two_commands_is_manual(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [feature.f.dependencies]
    a = "*"
    [feature.f.pypi-dependencies]
    b = "*"
    [environments]
    x = ["f"]
    """
    pkgs = [PY, conda("a", depends=["libfoo"]), conda("libfoo"), pypi("b", requires=["libfoo"])]
    m = workspace(tmp_path, manifest, {"default": {"linux-64": [PY]}, "x": {"linux-64": pkgs}})
    code, doc = run_json(capsys, m, "conda:libfoo")
    assert doc["plan"]["commands"] == []
    assert len(doc["plan"]["manual"]) == 2


def test_feature_with_a_target_task_survives(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [feature.f.dependencies]
    a = "*"
    [feature.f.target.linux-64.tasks]
    hi = "echo hi"
    [environments]
    x = ["f"]
    """
    pkgs = [conda("a", depends=["libfoo"]), conda("libfoo")]
    m = workspace(tmp_path, manifest, {"default": {"linux-64": []}, "x": {"linux-64": pkgs}})
    code, doc = run_json(capsys, m, "libfoo")
    assert doc["plan"]["manual"] == []
    assert len(doc["plan"]["commands"]) == 1


def test_no_note_when_environment_keeps_other_settings(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [environments.solo.dependencies]
    app = "*"
    [environments.solo.target.linux-64.tasks]
    hello = "echo hi"
    [environments.default.dependencies]
    app = "*"
    """
    pkgs = [conda("app", depends=["libfoo"]), conda("libfoo")]
    m = workspace(tmp_path, manifest, {"default": {"linux-64": pkgs}, "solo": {"linux-64": pkgs}})
    code, doc = run_json(capsys, m, "libfoo")
    assert doc["plan"]["notes"] == []


def test_dependency_groups_are_manual_and_follow_include_group(tmp_path, capsys):
    manifest = """
    [project]
    name = "demo"
    version = "0.1"
    [dependency-groups]
    core = ["requests"]
    dev = [{include-group = "core"}, "pytest"]
    [tool.pixi.workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [tool.pixi.environments]
    core = ["core"]
    dev = ["dev"]
    """
    pkgs = [PY, pypi("requests", requires=["urllib3"]), pypi("urllib3")]
    envs = {"default": {"linux-64": [PY]}, "core": {"linux-64": pkgs}, "dev": {"linux-64": pkgs}}
    m = workspace(tmp_path, manifest, envs, name="pyproject.toml")
    code, doc = run_json(capsys, m, "urllib3")
    assert doc["plan"]["commands"] == []
    paths = sorted(x["declaration"]["toml_path"] for x in doc["plan"]["manual"])
    assert paths == ["dependency-groups.core[0]", "dependency-groups.dev[0].core[0]"]
    hit = pair(doc, "dev", "linux-64")["roots_hit"][0]
    assert hit["declarations"][0]["toml_path"] == "dependency-groups.dev[0].core[0]"


def test_root_extras_activate_optional_dependencies(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [pypi-dependencies]
    a = { version = "*", extras = ["Fast"] }
    b = "*"
    """
    pkgs = [PY, pypi("a", requires=['d; extra == "fast"']), pypi("b", requires=["d"]), pypi("d")]
    m = workspace(tmp_path, manifest, {"default": {"linux-64": pkgs}})
    code, doc = run_json(capsys, m, "pypi:d")
    [cmd] = doc["plan"]["commands"]
    assert cmd["argv"][-3:] == ["--pypi", "a", "b"]


def test_root_extras_from_pep508(tmp_path, capsys):
    manifest = """
    [project]
    name = "demo"
    version = "0.1"
    dependencies = ["a[fast]"]
    [tool.pixi.workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    """
    pkgs = [PY, pypi("a", requires=['d; extra == "fast"']), pypi("d")]
    m = workspace(tmp_path, manifest, {"default": {"linux-64": pkgs}}, name="pyproject.toml")
    code, doc = run_json(capsys, m, "pypi:d")
    [cmd] = doc["plan"]["commands"]
    assert cmd["argv"][-2:] == ["--pypi", "a"]


def test_inline_host_dependencies_are_manual(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [environments.solo.host-dependencies]
    zlib = "*"
    """
    envs = {"default": {"linux-64": []}, "solo": {"linux-64": [conda("zlib")]}}
    m = workspace(tmp_path, manifest, envs)
    code, doc = run_json(capsys, m, "zlib")
    assert doc["plan"]["commands"] == []
    [item] = doc["plan"]["manual"]
    assert "--environment" in item["reason"]


def test_declaration_marker_false_for_the_pair(tmp_path, capsys):
    manifest = """
    [project]
    name = "demo"
    version = "0.1"
    dependencies = ["requests", "urllib3; sys_platform == 'win32'", "a[fast]; sys_platform == 'win32'"]
    [tool.pixi.workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64", "win-64"]
    """
    linux = [
        PY,
        pypi("requests", requires=["urllib3", "a"]),
        pypi("urllib3"),
        pypi("a", requires=['d; extra == "fast"']),
        pypi("d"),
    ]
    envs = {"default": {"linux-64": linux, "win-64": linux}}
    m = workspace(tmp_path, manifest, envs, name="pyproject.toml")
    code, doc = run_json(capsys, m, "pypi:urllib3", "-p", "linux-64")
    assert [h["declarations"][0]["toml_path"] for h in pair(doc, "default", "linux-64")["roots_hit"]] == [
        "project.dependencies[0]"
    ]
    [cmd] = doc["plan"]["commands"]
    assert cmd["argv"][5:] == ["--pypi", "requests"]
    code, doc = run_json(capsys, m, "pypi:d", "-p", "linux-64")  # a[fast] is not active on linux
    assert doc["results"][0]["roots_hit"] == []
    code, doc = run_json(capsys, m, "pypi:urllib3")  # on win-64 the declaration is a root
    [cmd] = doc["plan"]["commands"]
    assert cmd["argv"][5:] == ["--pypi", "requests", "urllib3"]
    assert [s["pair"] for s in cmd["scope"]] == ["default/linux-64", "default/win-64"]


@pytest.mark.parametrize(
    "marker",
    [
        'platform_release > "6" and platform_release < "7"',
        'platform_release >= "6" and platform_version != "x"',
        'platform_version == "a" or platform_release == "b"',
    ],
)
def test_unknown_marker_fields_three_valued(tmp_path, capsys, marker):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [pypi-dependencies]
    a = "*"
    b = "*"
    """
    pkgs = [PY, pypi("a", requires=[f"d ; {marker}"]), pypi("b", requires=["d"]), pypi("d")]
    m = workspace(tmp_path, manifest, {"default": {"linux-64": pkgs}})
    code, doc = run_json(capsys, m, "pypi:d")
    r = doc["results"][0]
    assert sorted(h["node"]["name"] for h in r["roots_hit"]) == ["a", "b"]
    assert "marker_undetermined" in [d["code"] for d in r["diagnostics"]]
    assert doc["plan"]["apply_blockers"]


def test_known_false_branch_decides_despite_unknown_field(tmp_path, capsys):
    manifest = """
    [workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    [pypi-dependencies]
    a = "*"
    b = "*"
    """
    marker = 'sys_platform == "win32" and platform_release > "6"'
    pkgs = [PY, pypi("a", requires=[f"d ; {marker}"]), pypi("b", requires=["d"]), pypi("d")]
    m = workspace(tmp_path, manifest, {"default": {"linux-64": pkgs}})
    code, doc = run_json(capsys, m, "pypi:d")
    r = doc["results"][0]
    assert [h["node"]["name"] for h in r["roots_hit"]] == ["b"]
    assert "marker_undetermined" not in [d["code"] for d in r["diagnostics"]]


def test_unreadable_manifest_is_an_error_not_a_traceback(tmp_path, capsys, monkeypatch):
    m = workspace(tmp_path, SHARED, shared_envs())
    real = Path.read_bytes

    def deny(self):
        if self == m:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: deny(self).decode())
    monkeypatch.setattr(Path, "read_bytes", deny)
    assert main(["libfoo", "--manifest-path", str(m)]) == 1
    assert main(["libfoo", "--manifest-path", str(m), "--apply", "-y"]) == 1
    assert "Permission denied" in capsys.readouterr().err


NAMESAKE = """
[project]
name = "demo"
version = "0.1"
dependencies = [{deps}]
[project.optional-dependencies]
test = [{test}]
[tool.pixi.workspace]
channels = ["conda-forge"]
platforms = ["linux-64"]
[tool.pixi.feature.test.tasks]
t = "true"
[tool.pixi.environments]
test = ["test"]
"""


@pytest.mark.parametrize(
    "deps,test,target",
    [
        ("", "\"six; sys_platform == 'linux'\", \"six; sys_platform == 'win32'\"", "six"),
        ("\"requests; sys_platform == 'linux'\", \"requests; sys_platform == 'win32'\"", "", "urllib3"),
    ],
)
def test_namesakes_removed_by_name_are_manual(tmp_path, capsys, deps, test, target):
    pkgs = [PY, pypi("six"), pypi("requests", requires=["urllib3"]), pypi("urllib3")]
    m = workspace(
        tmp_path,
        NAMESAKE.format(deps=deps, test=test),
        {"default": {"linux-64": pkgs}, "test": {"linux-64": pkgs}},
        name="pyproject.toml",
    )
    code, doc = run_json(capsys, m, f"pypi:{target}")
    assert doc["plan"]["commands"] == []
    [item] = doc["plan"]["manual"]
    assert "by name" in item["reason"] and "[1]" in item["reason"]
    before = {f: (tmp_path / f).read_bytes() for f in ("pyproject.toml", "pixi.lock")}
    assert main([f"pypi:{target}", "--manifest-path", str(m), "--apply", "-y"]) == 6
    assert before == {f: (tmp_path / f).read_bytes() for f in ("pyproject.toml", "pixi.lock")}


def test_namesakes_all_active_are_planned(tmp_path, capsys):
    deps = "\"requests; sys_platform == 'linux'\", \"requests; python_version >= '3'\""
    pkgs = [PY, pypi("requests", requires=["urllib3"]), pypi("urllib3")]
    m = workspace(
        tmp_path,
        NAMESAKE.format(deps=deps, test=""),
        {"default": {"linux-64": pkgs}, "test": {"linux-64": pkgs}},
        name="pyproject.toml",
    )
    code, doc = run_json(capsys, m, "pypi:urllib3")
    assert doc["plan"]["manual"] == []
    [cmd] = doc["plan"]["commands"]
    assert cmd["argv"][5:] == ["--pypi", "requests"]


@pytest.mark.parametrize("decl,blocks", [("urllib3", True), ("six", False)])
def test_unknown_marker_on_root_declaration(tmp_path, capsys, decl, blocks):
    manifest = f"""
    [project]
    name = "demo"
    version = "0.1"
    dependencies = ["requests", "{decl}; platform_release == '999'"]
    [tool.pixi.workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    """
    pkgs = [PY, pypi("requests", requires=["urllib3"]), pypi("urllib3"), pypi("six")]
    m = workspace(tmp_path, manifest, {"default": {"linux-64": pkgs}}, name="pyproject.toml")
    code, doc = run_json(capsys, m, "pypi:urllib3")
    [diag] = [d for d in doc["results"][0]["diagnostics"] if d["code"] == "marker_undetermined"]
    assert diag["source"] == "project.dependencies[1]" and diag["blocks_apply"] is blocks
    assert bool(doc["plan"]["apply_blockers"]) is blocks


def test_unknown_marker_on_root_resolved_to_conda_via_purl(tmp_path, capsys):
    manifest = """
    [project]
    name = "demo"
    version = "0.1"
    dependencies = ["requests", "urllib3; platform_release == '999'"]
    [tool.pixi.workspace]
    channels = ["conda-forge"]
    platforms = ["linux-64"]
    """
    pkgs = [
        PY,
        pypi("requests", requires=["urllib3"]),
        conda("urllib3-conda", purls=["pkg:pypi/urllib3@2.0"]),
    ]
    m = workspace(tmp_path, manifest, {"default": {"linux-64": pkgs}}, name="pyproject.toml")
    code, doc = run_json(capsys, m, "conda:urllib3-conda")
    [diag] = [d for d in doc["results"][0]["diagnostics"] if d["code"] == "marker_undetermined"]
    assert diag["blocks_apply"] is True
