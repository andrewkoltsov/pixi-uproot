"""Builds small pixi.lock (format v6) files for tests.

pixi itself is not needed: py-rattler reads these files the same way as lock files written by pixi.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path


def conda(name: str, version: str = "1.0", build: str = "h0_0", depends=(), purls=()) -> dict:
    return {
        "kind": "conda",
        "name": name,
        "version": version,
        "build": build,
        "depends": list(depends),
        "purls": list(purls),
    }


def pypi(name: str, version: str = "1.0", requires=()) -> dict:
    return {"kind": "pypi", "name": name, "version": version, "requires_dist": list(requires)}


def _q(s: str) -> str:
    return json.dumps(s)


def _url(pkg: dict, platform: str) -> str:
    if pkg["kind"] == "conda":
        return (
            f"https://conda.anaconda.org/conda-forge/{platform}/"
            f"{pkg['name']}-{pkg['version']}-{pkg['build']}.conda"
        )
    return f"https://files.pythonhosted.org/packages/xx/{pkg['name']}-{pkg['version']}-py3-none-any.whl"


def write_lock(path: Path, envs: dict[str, dict[str, list[dict]]]) -> Path:
    """envs: environment -> platform -> packages."""
    lines = ["version: 6", "environments:"]
    entries: dict[str, list[str]] = {}
    for env, plats in envs.items():
        lines += [
            f"  {env}:",
            "    channels:",
            "    - url: https://conda.anaconda.org/conda-forge/",
            "    indexes:",
            "    - https://pypi.org/simple",
            "    packages:",
        ]
        for plat, pkgs in plats.items():
            lines.append(f"      {plat}:")
            for pkg in pkgs:
                url = _url(pkg, plat)
                lines.append(f"      - {pkg['kind']}: {url}")
                entries.setdefault(url, _entry(pkg, url))
    lines.append("packages:")
    for url in sorted(entries):
        lines += entries[url]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _entry(pkg: dict, url: str) -> list[str]:
    h = hashlib.sha256(url.encode()).hexdigest()
    if pkg["kind"] == "conda":
        out = [f"- conda: {url}", f"  sha256: {h}", f"  md5: {h[:32]}"]
        if pkg["depends"]:
            out.append("  depends:")
            out += [f"  - {_q(d)}" for d in pkg["depends"]]
        out += ["  license: MIT", "  size: 1"]
        if pkg["purls"]:
            out.append("  purls:")
            out += [f"  - {_q(p)}" for p in pkg["purls"]]
        return out
    out = [f"- pypi: {url}", f"  name: {pkg['name']}", f"  version: {_q(pkg['version'])}", f"  sha256: {h}"]
    if pkg["requires_dist"]:
        out.append("  requires_dist:")
        out += [f"  - {_q(r)}" for r in pkg["requires_dist"]]
    return out
