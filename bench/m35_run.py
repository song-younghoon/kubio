"""Record each M35 rehearsal attempt, including its mandatory dry run and teardown."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from time import monotonic

from experiment import checkpoint, stamp

CAP = {"first": 19, "perf": 180, "service": 46, "hosts": 30, "demo": 18}
# A second attempt must be explicit. The comparison must never be restarted.
BUDGET = {"caps_s": CAP, "reserve_s": 32, "external_s": 5, "total_s": 330}


def command(phase, folder):
    name = folder / f"{phase}.json"
    if phase in ("first", "perf"):
        return [f"bench/m35_{phase}.py", str(name)]
    if phase == "hosts":
        return [
            "bench/m35_hosts.py",
            "bench/results/m35/hosts.example.json",
            "--practice",
            str(folder / "hosts"),
        ]
    cmd = [
        "examples/m35/demo.py",
        "--kubio",
        os.environ["KUBIO"],
        "--output",
        str(name),
    ]
    if phase == "service":
        cmd.append("--mixed")
    return cmd


def run(phase, root, attempt):
    root.mkdir(exist_ok=True)
    seal = root / "plan.json"
    if not seal.exists():
        checkpoint(seal, BUDGET)
    assert json.loads(seal.read_text()) == BUDGET
    previous = [json.loads(f.read_text()) for f in root.glob("*.wall.json")]
    same = [r for r in previous if r["phase"] == phase]
    assert all(not r["active"] for r in previous)
    assert len(same) + 1 == attempt and not any(r["passed"] for r in same)
    assert phase != "perf" or attempt == 1
    budget = min(CAP[phase], 325 - sum(r["elapsed_s"] for r in previous))
    assert budget >= CAP[phase]
    label = phase if attempt == 1 else f"{phase}-{attempt}"
    folder = root if attempt == 1 else root / label
    folder.mkdir(exist_ok=True)
    log = root / (label + ".wall.json")
    args = command(phase, folder)
    start = monotonic()
    row = {
        "phase": phase,
        "attempt": attempt,
        "started_utc": stamp(),
        "remaining_before_s": 325 - sum(r["elapsed_s"] for r in previous),
        "active": True,
        "passed": False,
        "steps": [],
    }
    checkpoint(log, row)
    try:
        for extra in (["--dry-run"], []):
            begin = monotonic()
            cmd = [sys.executable, "-B", *args, *extra]
            print(" ".join(cmd), flush=True)
            proc = subprocess.run(cmd, check=False, timeout=budget - (begin - start))
            row["steps"].append(
                {
                    "dry": bool(extra),
                    "seconds": monotonic() - begin,
                    "code": proc.returncode,
                }
            )
            proc.check_returncode()
        row["passed"] = True
    finally:
        row.update(
            active=False, end_utc=stamp(), elapsed_s=round(monotonic() - start, 4)
        )
        checkpoint(log, row)
        print(row, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase", choices=CAP)
    p.add_argument("output", type=Path)
    p.add_argument("--attempt", type=int, default=1)
    args = p.parse_args()
    if not __debug__:
        p.error("requires assertions")
    run(args.phase, args.output.resolve(), args.attempt)
