"""Limited ID correlation, never included in score. Local durations only."""

import argparse
import gzip
import json
import os
import signal
import struct
import tempfile
import time
from pathlib import Path

from experiment import checkpoint, digest, exclusive
from m8 import expire, work
from m8_report import require
from m20 import HERE, fingerprint, persist
from m20_audit import sample
from m21_perf import trial
from m22_perf import prepare
from m22_report import ledger, pct, tails

CAP = 19


def spec_for(out):
    d, bins = prepare("final")
    final = out.with_name("final.json")
    require(json.loads(final.read_bytes())["complete"], "finish main first")
    spent = float(final.with_suffix(".time").read_text())
    require(0 < spent <= 120 - CAP, "not enough final budget")
    meta = d["meta"]
    cfg = d["cfg"]
    cfg.update(
        stage="detail",
        jobs=[{**j, "group": "detail"} for j in cfg["jobs"][:2]],
        charged_s=spent,
        budget=CAP,
        estimate_s=16.1,
        primary=digest(final),
        rule="isolated diagnostic B X, stride 119 per 36000; not scored",
    )
    for name in ("driver", "B", "X"):
        path = work() / ("trace-load" if name == "driver" else "trace-" + name)
        bins[name] = path
        meta["paths"][name] = str(path)
        meta["env"]["executable"][name] = {
            "sha256": digest(path),
            "bytes": path.stat().st_size,
        }
    for p in (
        "m22detail.patch",
        "m22detail-server.patch",
        "build_m22detail.sh",
        "m22_detail.py",
    ):
        meta["env"]["inputs"][p] = digest(HERE / p)
    return d, bins


def run(out, dry):
    start = time.monotonic()
    spec, bins = spec_for(out)
    seal = out.with_suffix(".plan.json")
    require(not out.exists(), "new output")
    if dry:
        require(not seal.exists(), "fresh plan")
        checkpoint(seal, spec)
        print(json.dumps(spec["cfg"], indent=2))
        return
    require(json.loads(seal.read_bytes()) == spec, "dry run drift")
    data = {**spec, "complete": False, "rows": []}
    old = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, CAP - 4 - (time.monotonic() - start))
    try:
        os.environ["M22_LEDGER"] = "ledger.bin"
        for job in spec["cfg"]["jobs"]:
            row = {"job": job, "start_s": time.monotonic() - start}
            data["rows"].append(row)
            with tempfile.TemporaryDirectory(dir=work(), prefix="det.") as tmp:
                folder = Path(tmp)
                trial(folder, row, spec["cfg"], bins, spec["meta"])
                f = out.with_name(out.stem + "-" + job["arm"] + ".bin.gz")
                with f.open("xb") as writer:
                    writer.write(
                        gzip.compress((folder / "ledger.bin").read_bytes(), 1, mtime=0)
                    )
                row["ledger"] = digest(f)
                row["points"] = json.loads((folder / "points.json").read_bytes())
                row["events"] = (folder / "server.log").read_text()
            row["elapsed_s"] = time.monotonic() - start - row["start_s"]
            row["digest"] = fingerprint(row)
            persist(out, data)
        data["complete"] = True
    finally:
        os.environ.pop("M22_LEDGER", None)
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        data["elapsed_s"] = time.monotonic() - start
        persist(out, data)


def check(out):
    d = json.loads(out.read_bytes())
    cfg = d["cfg"]
    plan = json.loads(out.with_suffix(".plan.json").read_bytes())
    require(
        d["complete"]
        and all(d[k] == v for k, v in plan.items())
        and d["elapsed_s"] < CAP
        and cfg["primary"] == digest(out.with_name("final.json")),
        "detail seal",
    )
    require(
        [r["job"] for r in d["rows"]] == cfg["jobs"]
        and [j["arm"] for j in cfg["jobs"]] == ["B", "X"],
        "detail order",
    )
    summary = {}
    for r in d["rows"]:
        require(
            fingerprint({k: v for k, v in r.items() if k != "digest"}) == r["digest"],
            "row integrity",
        )
        s = sample(r, d["meta"], cfg)
        f = out.with_name(out.stem + "-" + s["arm"] + ".bin.gz")
        require(digest(f) == r["ledger"] and s["errors"] == 0, "diagnostic ledger")
        raw = gzip.decompress(f.read_bytes())
        successes = ledger(raw, r["metrics"])
        events = [
            json.loads(line)
            for line in r["events"].splitlines()
            if line.startswith("{")
        ]
        (shutdown,) = [e for e in events if e["event"] == "shutdown"]
        marks = [e for e in events if e["event"] == "sample"]
        server = {e["ticket"]: e for e in marks}
        expect = {i for _, _, _, i in successes if i % 119 == 0}
        require(
            shutdown["log_dropped_total"] == shutdown["pending"] == 0
            and len(marks)
            == len(server)
            == len(r["points"])
            == len({e["id"] for e in marks})
            and {p[0] for p in r["points"]} == set(server) == expect,
            "incomplete correlation",
        )
        deltas = []
        for i, taken, write in r["points"]:
            t0, t1, t2, state = struct.unpack_from("<qqqq", raw, 32 * i)
            event = server[i]
            require(
                0 <= taken <= t1 <= write <= t2 and state == 1, "local driver ordering"
            )
            a, b, c = (event[k] for k in ("attempt_ns", "headers_ns", "end_ns"))
            require(
                event["status"] == 200
                and event["done"]
                and event["generation"] == 1
                and event["pool"] == event["target"] == event["retries"] == 0
                and 0 <= a <= b <= c,
                "proxy ordering",
            )
            deltas.append(
                {
                    "claim_late": max(0, taken - t0),
                    "D": t1 - t0,
                    "to_write": write - t1,
                    "R": t2 - t1,
                    "receipt_to_attempt": a,
                    "until_headers": b - a,
                    "headers_to_end": c - b,
                    "receipt_to_end": c,
                }
            )
        summary[s["arm"]] = {
            "n": len(deltas),
            "p99_us": {k: pct([r[k] for r in deltas], 99) / 1e3 for k in deltas[0]},
            "all_requests": tails(successes),
        }
    return summary


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("out", type=Path)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--audit", action="store_true")
    args = p.parse_args()
    if args.audit:
        print(json.dumps(check(args.out), indent=2))
    else:
        with exclusive():
            run(args.out.resolve(), args.dry_run)
