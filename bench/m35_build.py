"""Read-only provenance. Run before disposing of the clean build directories."""

import json
import os
import subprocess
from pathlib import Path

from experiment import digest
from m35_perf import ORIGINAL, REVISIONS, binaries, build, work


def record(path):
    return {"path": str(path), "bytes": path.stat().st_size, "sha256": digest(path)}


def capture():
    root = work()
    rebuilt = {
        k: record(p)
        for k, p in {**binaries(), "lean": Path(os.environ["KUBIO_LEAN"])}.items()
    }
    original = {}
    for arm, f in [("X", "dist/m22_5/kubio-X"), ("K", "dist/m34/kubio")]:
        if Path(f).is_file():
            original[arm] = record(Path(f))
            assert original[arm]["sha256"] == ORIGINAL[arm]
    r = {
        "archives": {a: build(root, a) for a in REVISIONS},
        "original": original,
        "rebuilt": rebuilt,
        "tools": {
            k: subprocess.check_output(cmd, text=True).strip()
            for k, cmd in {
                "rustc": ["rustc", "-Vv"],
                "cargo": ["cargo", "-Vv"],
                "go": ["go", "version"],
                "cc": ["cc", "-dumpfullversion"],
                "python": ["python3", "-V"],
                "openssl": ["openssl", "version"],
            }.items()
        },
        "origin": {
            f: digest(root / "origin" / f)
            for f in ("Cargo.lock", "Cargo.toml", "src/main.rs")
        },
        "go_tests": record(root / "m22load.test"),
        "lean_flags": ["--release", "--locked", "--offline", "--no-default-features"],
    }
    return r


if __name__ == "__main__":
    print(json.dumps(capture(), indent=2, sort_keys=True))
