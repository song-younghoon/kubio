"""Inventory for a fresh validation directory, not a public release."""

import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = "9fb03b34b50f37a59fa9df6ae655dc1e4da36c2c"


def digest(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def build():
    work = Path(os.environ["KUBIO_WORK"])
    paths = {
        k: Path(os.environ[k])
        for k in ["KUBIO", "KUBIO_LEAN", "PEBBLE", "CHALLTESTSRV"]
    }
    paths.update(
        {
            "release": ROOT / "dist/m32/kubio",
            "installed_cli": ROOT / "dist/m32/kubio-migrate",
            "base": ROOT / "dist/m31/kubio",
            "base_cli": ROOT / "dist/m31/kubio-migrate",
            "zipapp": work / "kubio-migrate",
            "go": work / "load.test",
            "go10": work / "m10.test",
            "openssl": Path(shutil.which("openssl")),
            "python": Path(shutil.which("python3")),
        }
    )
    for arm in ["new", "lean"]:
        paths[f"test-{arm}"] = work / arm / "debug/kubio"
    inputs = set()
    for pattern in [
        "src/**/*.rs",
        "Cargo.toml",
        "Cargo.lock",
        "rust-toolchain.toml",
        "bench/m32*.py",
        "bench/load*.go",
        "bench/m10load/*.go",
        "tests/m32*.py",
        "tests/m31_admin.py",
        "tests/m27_reference.py",
        "tests/tls.py",
        "tests/reload.py",
        "tests/core.py",
        "tests/integration.rs",
        "tests/http3.py",
        "tests/proxy*.py",
        "tests/*requirements.txt",
        "scripts/kubio-migrate",
        "scripts/build_migrate.py",
        "scripts/migrate_rules.py",
        "scripts/migrate/*.py",
        "scripts/migrate/*.json",
        "examples/m32/*.in",
        "examples/m32/*.py",
    ]:
        inputs.update(p for p in ROOT.glob(pattern) if p.is_file())
    return {
        "base": BASE,
        "target": platform.machine() + "-" + platform.system(),
        "tools": {k: {"path": str(p), "sha256": digest(p)} for k, p in paths.items()},
        "inputs": {str(p.relative_to(ROOT)): digest(p) for p in sorted(inputs)},
        "versions": {
            cmd[0]: subprocess.check_output(cmd, text=True).strip()
            for cmd in [
                ["rustc", "-Vv"],
                ["cargo", "-V"],
                ["go", "version"],
                ["openssl", "version"],
                ["python3", "--version"],
            ]
        },
        "python": {
            x: importlib.metadata.version(x)
            for x in ("aioquic", "grpcio", "h2", "cryptography", "jsonschema", "ruff")
        },
        "pebble": "v2.10.3",
        "flags": "cargo build --release --locked --offline, new default http3, lean --no-default-features. No PGO.",
    }


if __name__ == "__main__":
    print(json.dumps(build(), indent=2, sort_keys=True))
