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
BASE = "b38f926938f913f8f9e8bdc06c64b85c6d3e1aa6"


def digest(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def build():
    work = Path(os.environ["KUBIO_WORK"])
    paths = {
        k: Path(os.environ[k])
        for k in [
            "KUBIO",
            "KUBIO_LEAN",
            "PEBBLE",
            "CHALLTESTSRV",
            "PROMTOOL",
            "NODE_EXPORTER",
            "PROMETHEUS",
        ]
    }
    paths.update(
        {
            "release": ROOT / "dist/m34/kubio",
            "installed_cli": ROOT / "dist/m34/kubio-migrate",
            "base": ROOT / "dist/m33/kubio",
            "base_cli": ROOT / "dist/m33/kubio-migrate",
            "zipapp": work / "kubio-migrate",
            "openssl": Path(shutil.which("openssl")),
            "python": Path(shutil.which("python3")),
        }
    )
    # A fresh clone does not contain the operator's earlier dist/ binaries.
    # Omit unobserved artifacts in a new experiment. Never write a historical
    # digest as a measurement of an absent file.
    for name in ("release", "installed_cli", "base", "base_cli"):
        if not paths[name].exists():
            del paths[name]
    for arm in ["new", "lean"]:
        paths[f"test-{arm}"] = work / arm / "debug/kubio"
    inputs = set()
    for pattern in [
        "src/**/*.rs",
        "Cargo.toml",
        "Cargo.lock",
        "rust-toolchain.toml",
        "bench/m33*.py",
        "bench/m34*.py",
        "bench/results/m33/decision.json",
        "bench/results/m33/SHA256SUMS",
        "bench/results/m33/build.json",
        "bench/results/m34/plan.json",
        "tests/m34*.py",
        "examples/m34/**/*.py",
        "examples/m34/**/*.yml",
        "bench/m32_run.py",
        "bench/results/m32/auto/auto.json",
        "bench/results/m32/build.json",
        "tests/m33*.py",
        "tests/docs.py",
        "tests/test_migrate*.py",
        "scripts/env.sh",
        "examples/m33/**/*.py",
        "examples/m33/**/*.yml",
        "examples/m33/*.in",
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
                ["openssl", "version"],
                ["python3", "--version"],
            ]
        },
        "python": {
            x: importlib.metadata.version(x)
            for x in ("aioquic", "grpcio", "h2", "cryptography", "jsonschema", "ruff")
        },
        "pebble": "v2.10.3",
        "prometheus": "3.13.7",
        "node_exporter": "1.13.1",
        "flags": "cargo build --release --locked --offline, new default http3, lean --no-default-features. No PGO.",
    }


if __name__ == "__main__":
    print(json.dumps(build(), indent=2, sort_keys=True))
