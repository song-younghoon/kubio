"""Bind builds and references to inputs without including any live credentials."""

import json
import os
from pathlib import Path

import m29_build
from m26_model import ROOT, sha


def inventory(work):
    result = m29_build.inventory(work)
    result["base"] = "6d9c81fcf1dea68d1e39fd4575d2ce693c0c01cc"
    result["build"] = (
        "cargo build --locked --release (lean adds --no-default-features), no PGO"
    )
    for label, path in (
        ("M29", "m29/kubio"),
        ("M29_cli", "m29/kubio-migrate"),
        ("installed", "m30/kubio"),
        ("installed_cli", "m30/kubio-migrate"),
    ):
        p = ROOT / "dist" / path
        result["paths"][label] = str(p)
        result["sha256"][label] = sha(p)
    result["previous_cli"] = m29_build.version(result["paths"]["M29_cli"], "--version")
    for pattern in (
        "bench/m30*.py",
        "bench/m30_run.sh",
        "examples/m30/*.py",
        "examples/m30/Caddyfile.in",
        "tests/m30*.py",
        "tests/m22_streams.py",
        "tests/tls.py",
        "bench/m2[4567]*.py",
        "bench/m2[45678]_run.sh",
    ):
        for path in ROOT.glob(pattern):
            result["inputs"][str(path.relative_to(ROOT))] = sha(path)
    return result


if __name__ == "__main__":
    print(
        json.dumps(inventory(Path(os.environ["KUBIO_WORK"])), indent=2, sort_keys=True)
    )
