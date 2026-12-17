"""One clock ledger for all live M37 attempts. Require a dry-run before every phase."""

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from experiment import checkpoint, digest
from m36_contract import REGRESS, suite

CAPS = {"smoke": 25, "shop": 35, "edge": 50, "orders": 12, "perf": 170}
EXTRA = {"grpc": 15}
ROOT = Path(__file__).resolve().parents[1]


def smoke(work, folder, deadline):
    bins = {
        "B": work / "N/target/release/kubio",
        "lean_debug": work / "lean/target/debug/kubio",
    }
    for name, d in [("default", "N"), ("lean", "lean")]:
        files = [
            p
            for p in (work / d / "target/debug").rglob("integration-*")
            if not p.suffix and p.is_file() and os.access(p, os.X_OK)
        ]
        assert len(files) == 1
        bins[name] = files[0]
    seal = {
        "markers": REGRESS,
        "binary": {key: digest(value) for key, value in bins.items()},
        "cap_s": CAPS["smoke"],
    }
    checkpoint(folder / "smoke.plan.json", seal)
    print(
        "smoke dry-run", len(REGRESS), "parallel suites", CAPS["smoke"], "s", flush=True
    )
    rows = {}
    with (
        tempfile.TemporaryDirectory(dir=work) as tmp,
        ThreadPoolExecutor(max_workers=len(REGRESS)) as pool,
    ):
        tasks = {
            name: pool.submit(suite, name, work / "N", bins, Path(tmp), deadline - 2)
            for name in REGRESS
        }
        for key, f in tasks.items():
            rows[key] = f.result()
            checkpoint(folder / "smoke.json", rows)
            print(key, rows[key]["exit"], rows[key]["markers"])
    assert all(
        rows[k]["exit"] == 0 and rows[k]["markers"] == markers
        for k, markers in REGRESS.items()
    )


def run(phase, base):
    if not __debug__:
        raise ValueError("assertions required for M37 time limits")
    base.mkdir(exist_ok=True)
    work = Path(os.environ["KUBIO_WORK"]).resolve()
    binary = work / "N/target/release/kubio"
    assert Path(os.environ["KUBIO"]).resolve() == binary and __debug__
    logs = [json.loads(f.read_bytes()) for f in base.glob("*.wall.json")]
    assert not any(r["active"] for r in logs)
    old = [r for r in logs if r["phase"] == phase]
    assert not any(r["ok"] for r in old)
    if phase == "perf":
        assert not old and all(
            any(r["phase"] == key and r["ok"] for r in logs)
            for key in CAPS
            if key != "perf"
        )
    remaining = 325 - sum(r["seconds"] for r in logs)
    cap = (
        min(CAPS[phase], 30 - sum(r["seconds"] for r in old))
        if phase == "smoke"
        else (CAPS | EXTRA)[phase]
    )
    assert remaining >= cap >= 10
    key = phase if not old else f"{phase}-{len(old) + 1}"
    folder = base if not old else base / key
    folder.mkdir(exist_ok=True)
    wall = base / (key + ".wall.json")
    start = monotonic()
    deadline = start + cap
    row = {
        "phase": phase,
        "attempt": 1 + len(old),
        "remaining": remaining,
        "cap": cap,
        "binary": digest(binary),
        "active": True,
        "ok": False,
        "steps": [],
        "utc": datetime.now(UTC).isoformat(),
    }
    checkpoint(wall, row)
    try:
        if phase == "smoke":
            smoke(work, folder, deadline)
        else:
            out = folder / (phase + ".json")
            cmd = [sys.executable, "-B"] + {
                "perf": ["bench/m37_perf.py", out],
                "orders": ["examples/m35/demo.py", "--kubio", binary, "--output", out],
                "edge": ["bench/m37_edge.py", out],
                "grpc": ["bench/m37_grpc.py", out],
                "shop": ["examples/m37/demo.py", out],
            }[phase]
            for extra in (["--dry-run"], []):
                t = monotonic()
                with subprocess.Popen(
                    cmd + extra, start_new_session=True, stdout=subprocess.PIPE
                ) as proc:
                    try:
                        output = proc.communicate(timeout=deadline - t - 0.5)[0]
                    except BaseException:
                        if proc.poll() is None:
                            os.killpg(proc.pid, signal.SIGKILL)
                            proc.wait()
                        raise
                row["steps"].append(
                    {
                        "dry": bool(extra),
                        "code": proc.returncode,
                        "seconds": monotonic() - t,
                    }
                )
                if extra and phase in ("shop", "edge", "grpc"):
                    checkpoint(out.with_suffix(".plan.json"), json.loads(output))
                else:
                    print(output.decode()[:2200], flush=True)
                if proc.returncode:
                    raise RuntimeError(f"{key} step failed")
                if extra:
                    print("dry-run OK", phase, cap, "s", flush=True)
        row["ok"] = True
    finally:
        row.update(active=False, seconds=monotonic() - start)
        checkpoint(wall, row)
        print(json.dumps(row))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=CAPS | EXTRA)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    run(args.phase, args.folder.resolve())
