"""Bind M31 variants, pinned references, test fixtures and the installed pair."""

import json
import os
from pathlib import Path

import m29_build
import m30_build
from m26_model import ROOT, sha


def inventory(work):
    inv = m30_build.inventory(work)
    inv["base"] = "205202f60c035a0764fbac1a37a07a33e83e6ae7"
    for kind, label in (("", "kubio"), ("_cli", "kubio-migrate")):
        key = "installed" + kind
        p = ROOT / "dist/m31" / label
        for field, value in [("paths", str(p)), ("sha256", sha(p))]:
            inv[field]["M30" + kind] = inv[field][key]
            inv[field][key] = value
    inv["previous_cli"] = m29_build.version(inv["paths"]["M30_cli"], "--version")
    for pattern in [
        "bench/m31*.py",
        "bench/m31_run.sh",
        "examples/m31/*.py",
        "examples/m31/Caddyfile.in",
        "tests/m31*.py",
        "tests/m2[456]*.py",
        "tests/m23*.py",
        "tests/m22*.py",
        "tests/m21*.py",
        "tests/m23-requirements.txt",
    ]:
        for p in ROOT.glob(pattern):
            inv["inputs"][str(p.relative_to(ROOT))] = sha(p)
    return inv


if __name__ == "__main__":
    print(
        json.dumps(inventory(Path(os.environ["KUBIO_WORK"])), indent=2, sort_keys=True)
    )
