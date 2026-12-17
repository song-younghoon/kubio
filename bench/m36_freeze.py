"""Pin binaries, source hashes and the primary acceptance gate before scoring."""

import argparse
import json
import os
import platform
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from experiment import digest
from m36_bridge import REVISIONS
from m36_diag import BINDIR, WORK, template

BASE = "59c9e2f7168e0210aaf2cb3be0132d14ba29216a"
K = "14793b836ff8036c233762d366525988ef97bb4a"
X = "c0d61fb1491a01de53dab57d132568f612535583"


def criteria():
    return {
        "use_case": "64 independently referenced HTTP pools after use",
        "template": template(64, 64, "pool"),
        "connection_contract": "one downstream connection; 64 verified GETs; one keep-alive socket at origin per pool; no in-flight or queued requests; no prior control query",
        "primary": "median total PSS, three snapshots starting 40 ms after final response, 20 ms between readings. paired medians of K-B KiB and 100*(K-B)/K",
        "order": ["KK", "KB", "BK", "BK", "KB"],
        "support": [1, 16],
        "wins_min": 3,
        "kib_min": 1024,
        "pct_min": 5,
        "noise": "greater than absolute percent change of the one KK pair",
        "other_pss": "stop if 3 or more of 4 pairs increase over 5% in F/W/H or 1/16 pools",
        "performance": "stop CPU >5% or RPS <-5% in >=3/4; hold p99 >2x in >=2/4, W down 4/4, F E p99 >10ms or >36 failed reservations, response/transport error",
        "function": "require all trial receipts, correct TLS and isolation, drain, and independent M35 contracts",
        "cold": "review paired delays and any repeat increase; hold unresolved costs. Inspect paired median increases >20% and >500 us in >=3 slower pairs separately.",
        "excluded": "no PGO, no past load, no host access, no production cutover",
    }


def inputs(root):
    return {
        str(f.relative_to(root)): digest(f)
        for f in [
            root / "Cargo.toml",
            root / "Cargo.lock",
            root / "rust-toolchain.toml",
            *sorted((root / "src").rglob("*.rs")),
        ]
    }


def build(base):
    for name in ("RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS"):
        assert name not in os.environ
    arms = {}
    for a, rev in {"X": X, **REVISIONS, "K": K, "B": K, "lean": K}.items():
        src = WORK / a
        binary = src / BINDIR
        arms[a] = {
            "commit": rev,
            "inputs": inputs(src),
            "features": [] if a == "lean" else ["http3"],
            "patch": a in ("B", "lean"),
            "sha256": digest(binary),
            "bytes": binary.stat().st_size,
            "path": f"$WORK/{a}/{BINDIR}",
        }
    assert arms["lean"]["inputs"] == arms["B"]["inputs"]
    assert arms["K"]["inputs"] == inputs(Path("."))
    assert {
        k for k, v in arms["K"]["inputs"].items() if v != arms["B"]["inputs"][k]
    } == {"src/proxy/transport.rs", "src/proxy.rs"}
    return {
        "time": datetime.now(UTC).isoformat(),
        "base": BASE,
        "commit_diff": "X to K added bcrypt and fastrand direct dependencies. K and M35 product identical.",
        "system": platform.platform(),
        "tools": {
            key: subprocess.check_output(cmd, text=True).strip()
            for key, cmd in {
                "rustc": ["rustc", "-Vv"],
                "cargo": ["cargo", "-V"],
                "go": ["go", "version"],
                "python": ["python3", "-V"],
                "openssl": ["openssl", "version"],
            }.items()
        },
        "env": {
            "CARGO_BUILD_JOBS": 10,
            "flags": ["--locked", "--release", "--offline"],
            "RUSTFLAGS": None,
            "PGO": False,
        },
        "arms": arms,
        "candidate": digest(base / "candidate.patch"),
        "diagnostic": digest(base / "diag.json"),
        "criteria": criteria(),
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    args = p.parse_args()
    if not __debug__:
        p.error("assertions required")
    data = build(args.root)
    with (args.root / "build.json").open("x") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
