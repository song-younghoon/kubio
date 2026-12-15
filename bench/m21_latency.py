"""Triggered F diagnosis only. Charge it against the original performance budget."""

import argparse
import json
import signal
import tempfile
import time
from pathlib import Path

from experiment import checkpoint, exclusive, stamp
from m8 import expire, work
from m8_report import require
from m20 import fingerprint, persist
from m21_perf import BUDGET, plan, prepare, trial
from m21_perf_report import paired, report, validate
from products import digest

CAP = 24


def diagnosis(primary):
    spent = float(primary.with_suffix(".time").read_text())
    summary = report(primary, plan())
    require(summary["main"]["F"]["alerts"]["p99"], "no alert to investigate")
    require(summary["elapsed_s"] <= spent <= BUDGET - CAP, "no remaining time")
    return {
        "phase": "L2",
        "primary": digest(primary),
        "charged_s": spent,
        "remaining_s": BUDGET - spent,
        "budget": CAP,
        "prepare_s": 1,
        "warmup": 1,
        "duration": 3,
        "setup_cleanup_per_window_s": 0.55,
        "reserve_s": 4,
        "estimate_s": 23.2,
        "jobs": [j for j in plan()["jobs"] if j["case"] == "F" and j["group"] == "main" and j["block"] <= 2],
        "intent": "AB/BA without concurrent operator activity, identical F inputs. Never replace primary.",
        "checks": "p99 > 2x or > 10 ms, missed + errors <= 0.1%, compare launch/service and runqueue waits.",
    }


def execute(path, primary, cfg, dry):
    start = time.monotonic()
    seal = path.with_suffix(".plan.json")
    expected, bins = prepare()
    expected["cfg"] = cfg
    require(expected["meta"] == json.loads(primary.read_bytes())["meta"], "changed environment")
    require(not path.exists(), "fresh output required")
    if dry:
        require(not seal.exists(), "plan already exists")
        checkpoint(seal, expected)
        print(json.dumps(cfg, indent=2))
        return
    require(json.loads(seal.read_bytes()) == expected, "plan mismatch")
    data = {**expected, "rows": [], "complete": False}
    old = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, CAP - cfg["reserve_s"])
    try:
        for job in cfg["jobs"]:
            row = {"job": job, "start_s": time.monotonic() - start, "started_utc": stamp()}
            data["rows"].append(row)
            with tempfile.TemporaryDirectory(dir=work(), prefix="latency.") as directory:
                trial(Path(directory), row, cfg, bins, expected["meta"])
            row["elapsed_s"] = time.monotonic() - start - row["start_s"]
            row["digest"] = fingerprint(row)
            persist(path, data)
        data["complete"] = True
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        data.update(in_flight=False, elapsed_s=time.monotonic() - start)
        persist(path, data)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("primary", type=Path)
    parser.add_argument("path", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--audit", action="store_true")
    args = parser.parse_args()
    cfg = diagnosis(args.primary)
    if args.audit:
        raw = json.loads(args.path.read_bytes())
        require(raw["meta"] == json.loads(args.primary.read_bytes())["meta"], "input mismatch")
        samples = validate(raw, json.loads(args.path.with_suffix(".plan.json").read_bytes()), cfg)
        charged = float(args.path.with_suffix(".time").read_text())
        require(raw["elapsed_s"] <= charged <= CAP, "over budget")
        result = paired(*[[s for s in samples if s["arm"] == arm] for arm in "AB"], primary=False)
        print(
            json.dumps({"total_s": cfg["charged_s"] + charged, "samples": samples, "pairs": result}, indent=2)
        )
    else:
        with exclusive():
            execute(args.path, args.primary, cfg, args.dry_run)


if __name__ == "__main__":
    main()
