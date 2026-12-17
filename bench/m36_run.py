"""Shared accounting for the bounded, sequential loopback trials."""

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from experiment import checkpoint

CAPS = {"diag": 32, "pools": 26, "contract": 36, "life": 46, "perf": 169}
POLICY = {"caps": CAPS, "reserve": 16, "outside": 5, "total": 330, "L2": 180}
# Use part of the preallocated reserve for intermediate revision analysis.
# Cold repeats use released contract time (only after success).
LIMITS = {**CAPS, "bridge": 15, "cold": 10, "fixed": 29}


def run(name, base):
    base.mkdir(exist_ok=True)
    plan = base / "plan.json"
    if not plan.exists():
        checkpoint(plan, POLICY)
    assert json.loads(plan.read_bytes()) == POLICY
    logs = [json.loads(f.read_bytes()) for f in base.glob("*.wall.json")]
    assert all(not r["active"] for r in logs)
    old = [r for r in logs if r["phase"] == name]
    assert not any(r["ok"] for r in old)
    assert name not in {"perf", "fixed"} or not old
    n = len(old) + 1
    remaining = 325 - sum(r["seconds"] for r in logs)
    assert remaining >= LIMITS[name]
    if name == "fixed":
        assert any(r["ok"] and r["phase"] == "perf" for r in logs)
        assert (
            sum(r["seconds"] for r in logs if r["phase"] in {"perf", "fixed"})
            + LIMITS[name]
            <= CAPS["perf"]
        )
    if name == "cold":
        assert any(r["ok"] and r["phase"] == "contract" for r in logs)
        assert (
            sum(r["seconds"] for r in logs if r["phase"] in {"cold", "contract"})
            + LIMITS[name]
            <= CAPS["contract"]
        )
    key = name if not old else f"{name}-{n}"
    folder = base if not old else base / key
    folder.mkdir(exist_ok=True)
    path = base / (key + ".wall.json")
    assert not path.exists()
    row = {
        "phase": name,
        "attempt": n,
        "active": True,
        "ok": False,
        "remaining": remaining,
        "steps": [],
        "utc": datetime.now(UTC).isoformat(),
    }
    command = [
        sys.executable,
        "-B",
        "bench/m36_" + ("diag" if name == "pools" else name) + ".py",
        str(folder / (name + ".json")),
    ]
    if name == "pools":
        command.append("--score")
    start = monotonic()
    checkpoint(path, row)
    try:
        for extra in (["--dry-run"], []):
            t = monotonic()
            p = subprocess.run(
                command + extra, check=False, timeout=LIMITS[name] - (t - start)
            )
            row["steps"].append(
                {"dry": bool(extra), "code": p.returncode, "seconds": monotonic() - t}
            )
            p.check_returncode()
        row["ok"] = True
    finally:
        row.update(active=False, seconds=monotonic() - start)
        checkpoint(path, row)
        print(json.dumps(row))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=LIMITS)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    if not __debug__:
        parser.error("checks required")
    run(args.phase, args.out.resolve())
