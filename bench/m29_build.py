"""Inventory the locked Rust build, reference tools, CLI and replay inputs."""

import json
import os
import subprocess
import sys
from pathlib import Path

from m26_model import ROOT, sha


def version(*args):
    return subprocess.check_output(args, text=True).strip()


def inventory(w):
    paths = {
        "C": Path("/usr/bin/caddy"),
        "X": w / "new/release/kubio",
        "lean": w / "lean/release/kubio",
        "cli": w / "kubio-migrate",
        "origin": w / "m21-origin-target/release/rust-origin",
        **{
            k: w / target / "release/kubio"
            for k, target in [("M24", "ancient"), ("M25", "old"), ("M26", "base")]
        },
        **{f"M{n}": ROOT / f"dist/m{n}/kubio" for n in (27, 28)},
        "M28_cli": ROOT / "dist/m28/kubio-migrate",
        "load": w / "load.test",
        "load10": w / "m10.test",
        "load22": w / "m22load.test",
    }
    patterns = [
        "Cargo.*",
        "rust-toolchain.toml",
        "src/**/*.rs",
        "tests/*.rs",
        "scripts/build_migrate.py",
        "scripts/kubio-migrate",
        "scripts/migrate_rules.py",
        "scripts/migrate/*.py",
        "scripts/migrate/*.json",
        "tests/test_migrate*.py",
        "tests/m2[789]*.py",
        "tests/m21_origin.patch",
        "bench/m29*.py",
        "bench/m29_run.sh",
        "bench/m28*.py",
        "examples/m28/Caddyfile.in",
        "examples/m29/*.py",
        "examples/m29/Caddyfile.in",
        "docs/m22-matrix.json",
        "bench/rust-origin/Cargo.*",
        "bench/rust-origin/src/**/*.rs",
    ]
    return {
        "base": "6822bfdb8670134be5627f84df077b6b3aad1bf9",
        "rustc": version("rustc", "-Vv"),
        "cargo": version("cargo", "-V"),
        "go": version("go", "version"),
        "python": sys.version,
        "caddy": version(paths["C"], "version"),
        "cli": version(paths["cli"], "--version"),
        "previous_cli": version(paths["M28_cli"], "--version"),
        "features": {"X": "default http3", "lean": "--no-default-features"},
        "build": "cargo build --locked --release, no PGO",
        "paths": {k: str(p) for k, p in paths.items()},
        "sha256": {k: sha(p) for k, p in paths.items()},
        "inputs": {
            str(p.relative_to(ROOT)): sha(p)
            for pattern in patterns
            for p in ROOT.glob(pattern)
            if p.is_file()
        },
    }


if __name__ == "__main__":
    print(
        json.dumps(inventory(Path(os.environ["KUBIO_WORK"])), indent=2, sort_keys=True)
    )
