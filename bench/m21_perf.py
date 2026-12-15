"""M21 regression only. Does not build, train or start extended tests.

python3 -B bench/m21_perf.py --output bench/results/m21/perf.json --dry-run
python3 -B bench/m21_perf.py --output bench/results/m21/perf.json
python3 -B bench/m21_perf.py --audit bench/results/m21/perf.json

Use the same --resume flag on both dry run and execution after a clean interruption.
The plan and checkpoint keep the original elapsed time and completed order.
"""

import argparse
import contextlib
import json
import os
import signal
import socket
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import products
from experiment import checkpoint, environment, exclusive, restore, stamp
from m8 import expire, work
from m8_report import require
from m11_cpu import topology
from m20 import HERE, check_prefix, fingerprint, persist
from m20_sample import configure, normalized, sample

BUDGET = 150
RESERVE = 5
INTERVAL = 0.5
ORDERS = ("AB", "BA", "BA", "AB")


def schedule():
    jobs = []

    def add(group, case, block, pos, arm, scrape=False):
        jobs.append({"group": group, "case": case, "block": block, "pos": pos, "arm": arm, "scrape": scrape})

    for case in "HW":
        add("capacity", case, 1, 1, "direct")
    for case in "HWF":
        for block, order in enumerate(ORDERS, 1):
            for pos, arm in enumerate(order, 1):
                add("main", case, block, pos, arm)
    for block, directions in enumerate(((False, True), (True, False)), 1):
        for pos, enabled in enumerate(directions, 1):
            add("scrape", "F", block, pos, "B", enabled)
    return jobs


def plan():
    jobs = schedule()
    # Per-window allowance includes process creation, readiness, stop, snapshots and checkpoint.
    estimate = 2 + len(jobs) * (1 + 3 + 0.55) + RESERVE
    require(estimate <= BUDGET, "stage too large")
    return {
        "phase": "L2",
        "jobs": jobs,
        "warmup": 1,
        "duration": 3,
        "budget": BUDGET,
        "prepare_s": 2,
        "setup_cleanup_per_window_s": 0.55,
        "reserve_s": RESERVE,
        "estimate_s": estimate,
        "scrape_interval_s": INTERVAL,
        "alerts": [
            "at least 3/4 CPU per success increases and median paired change > +5%",
            "at least 3/4 success RPS decreases and median paired change < -5%",
            "at least 2/4 p99 ratios > 2",
            "F per trial: scheduled p99 <= 10 ms and 1000*(errors+missed) <= 36000",
            "F failures on A and B reported separately; timeouts are a subset of errors",
        ],
        "scrape": "Only B/F off-on and on-off, optional metrics client. Default counters always on.",
        "abort": "record partial data, terminate child scopes, never re-run completed rows",
    }


def prepare():
    root = work()
    certs = root / "m8-certs"
    bins = {
        "driver": root / "m20load",
        "rust": root / "origin20-target/release/rust-origin",
        "A": root / "kubio-A",
        "B": root / "kubio-B",
    }
    prior = json.loads((HERE / "results/m20/manifest.json").read_text())
    layout = topology()
    sources = [
        HERE / p
        for p in (
            "m21_perf.py",
            "m21_perf_report.py",
            "m20.py",
            "m20_sample.py",
            "m20_audit.py",
            "m20_counts.py",
            "m10_resources.py",
            "m11_cpu.py",
            "m8_server.py",
            "products.py",
            "m8.py",
            "m10.py",
            "m11.py",
            "m14.py",
            "m17.py",
            "experiment.py",
            "m10load/main.go",
            "rust-origin/src/main.rs",
            "rust-origin/Cargo.lock",
            "rust-origin/Cargo.toml",
            "build_m20tools.sh",
            "m12load.patch",
            "m13load.patch",
            "m13_dist.patch",
            "m17load.patch",
            "m19load.patch",
            "m20load.patch",
            "m17origin.patch",
            "m19origin.patch",
            "m20origin.patch",
        )
    ]
    env = environment({**bins, "caddy": products.binary("caddy")}, layout["allowed"], sources)
    for name, sha in prior["inputs"].items():
        require(env["inputs"][name] == sha, "changed M20 measurement source " + name)
    records = env["executable"]
    require(
        records["A"] != records["B"] and prior["executables"]["P"] not in (records["A"], records["B"]),
        "expected two distinct general builds",
    )
    require((certs / "leaf.key").is_file(), "prepare local test certificates")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        directory = Path(tmp)
        _, files = configure("K", directory, 18080, 18443, 19000, certs, bins["A"])
        template = normalized(files, directory, 18080, 18443, 19000)
    meta = {
        "env": env,
        "layout": layout,
        "paths": {a: str(path) for a, path in bins.items()},
        "templates": {"A": template, "B": template},
        "prior": {a: prior["executables"][a] for a in ("K", "P", "rust", "driver")},
        "certs": {p: products.digest(certs / p) for p in ("ca.pem", "leaf.pem")},
        "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
    }
    return {"schema": "m21-perf", "cfg": plan(), "meta": meta}, bins


def scrape(path):
    """Same private socket protocol as the CLI. Only loopback fixture labels exist here."""
    start = time.monotonic_ns()
    with socket.socket(socket.AF_UNIX) as stream:
        stream.settimeout(0.35)
        stream.connect(str(path))
        stream.sendall(b"metrics\n")
        with stream.makefile("rb") as f:
            payload = f.read(1024 * 1024 + 1)
    end = time.monotonic_ns()
    require(len(payload) <= 1024 * 1024 and payload.startswith(b"OK\n"), "metrics request failed")
    return {"start_ns": start, "end_ns": end, "payload": payload[3:].decode()}


def poll_metrics(directory, row, stop):
    # Timing is not inferred from the planned delay. Only replies entirely inside
    # the driver's measured interval are counted by the offline validator.
    folder = directory / ".kubio"
    while not stop.wait(0.01):
        if "server" in row:
            break
    else:
        return
    fd = os.open(folder, os.O_DIRECTORY)
    try:
        path = Path(f"/proc/self/fd/{fd}/kubio.toml.sock")
        due = time.monotonic() + INTERVAL / 2
        while not stop.wait(max(0, due - time.monotonic())):
            if "window_ns" in row:
                return
            row["scrapes"].append(scrape(path))
            due += INTERVAL
    finally:
        os.close(fd)


@contextlib.contextmanager
def collect(folder, row):
    row["scrapes"] = []
    if not row["job"]["scrape"]:
        yield
        return
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(poll_metrics, folder, row, stop)
        try:
            yield
        finally:
            stop.set()
        future.result()


def trial(folder, row, cfg, bins, meta):
    # M20's K selects the general configuration adapter. Its process, driver,
    # cgroup snapshots, body validation and socket cleanup run unchanged.
    job = row["job"]
    arm = job["arm"]
    if arm == "direct":
        sample(folder, row, cfg, bins, meta)
        return
    with collect(folder, row):
        row["job"] = {**job, "arm": "K"}
        try:
            sample(
                folder, row, cfg, {**bins, "K": bins[arm]}, {**meta, "templates": {"K": meta["templates"][arm]}}
            )
        finally:
            row["job"] = job


def run(out, dry, resume):
    start = time.monotonic()
    seal = out.with_suffix(".plan.json")
    require(out.suffix == ".json" and out.parent.is_dir(), "choose an output .json in an existing directory")
    expected, bins = prepare()
    if dry and not resume:
        require(not out.exists() and not seal.exists(), "new output required")
        checkpoint(seal, expected)
    require(seal.is_file() and json.loads(seal.read_text()) == expected, "dry-run missing or inputs changed")
    data = restore(out, expected, resume)
    cfg = expected["cfg"]
    jobs = cfg["jobs"]
    check_prefix(data, jobs)
    spent = data.get("elapsed_s", 0)
    require(
        not data.get("in_flight") and 0 <= spent < BUDGET - RESERVE, "unknown interrupted time or no budget"
    )
    remaining = jobs[len(data["rows"]) :]
    print(
        f"{len(remaining)} intervals, {4 * len(remaining)}s load, {cfg['estimate_s']}s original estimate, "
        f"{BUDGET - spent:.3f}s remaining including {RESERVE}s reserve",
        flush=True,
    )
    print(
        " ".join(
            f"{job['case']}{job['block']}/{job['arm']}{'+' if job['scrape'] else ''}" for job in remaining
        ),
        flush=True,
    )
    for alert in cfg["alerts"]:
        print(alert, flush=True)
    if dry:
        return

    def elapsed():
        return spent + time.monotonic() - start

    require(elapsed() + len(remaining) * 4 < BUDGET - RESERVE, "insufficient remaining budget")
    old_alarm = signal.signal(signal.SIGALRM, expire)
    row = None
    try:
        signal.setitimer(signal.ITIMER_REAL, BUDGET - RESERVE - elapsed())
        data.update(complete=False, in_flight=True)
        persist(out, data)
        for job in remaining:
            require(elapsed() + 4 < BUDGET - RESERVE, "budget exhausted")
            row = {"job": job, "start_s": elapsed(), "started_utc": stamp(), "loadavg": os.getloadavg()}
            with tempfile.TemporaryDirectory(dir=work(), prefix="m21p.") as tmp:
                trial(Path(tmp), row, cfg, bins, expected["meta"])
            row["elapsed_s"] = elapsed() - row["start_s"]
            row["digest"] = fingerprint(row)
            data["rows"].append(row)
            row = None
            data["elapsed_s"] = elapsed()
            persist(out, data)
            print(
                len(data["rows"]),
                job,
                round(data["rows"][-1]["metrics"]["rps"]),
                f"{BUDGET - elapsed():.2f}s left",
                flush=True,
            )
        data["complete"] = True
    except BaseException as error:
        pids = [row[k]["pid"] for k in ("server", "client", "origin") if row and k in row]
        data.setdefault("interruptions", []).append(
            {
                "partial": row,
                "reason": repr(error),
                "elapsed_s": elapsed(),
                "recorded_pids": pids,
                "still_present": [p for p in pids if Path(f"/proc/{p}").exists()],
            }
        )
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_alarm)
        data.update(in_flight=False, elapsed_s=elapsed(), end_utc=stamp())
        persist(out, data)
    require(elapsed() <= BUDGET, "budget exceeded")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--audit", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if args.audit:
        from m21_perf_report import report

        require(not args.dry_run and not args.resume, "offline audit takes only a results file")
        print(json.dumps(report(args.audit, plan()), indent=2, allow_nan=False))
        return
    with exclusive():
        run(args.output.resolve(), args.dry_run, args.resume)


if __name__ == "__main__":
    main()
