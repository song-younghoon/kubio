"""Sealed short campaigns. Uses the unchanged M21 process, request and cleanup protocol."""

import argparse
import gzip
import json
import os
import signal
import tempfile
import time
from pathlib import Path

import products
from experiment import checkpoint, environment, exclusive, stamp
from m8 import expire, work
from m8_report import require
from m11_cpu import topology
from m20 import HERE, fingerprint, persist
from m20_sample import configure, normalized
from m21_perf import trial

BUDGET = {"smoke": 8, "split": 110, "final": 120}


def plan(stage):
    jobs = []

    def add(group, case, orders):
        for block, order in enumerate(orders, 1):
            for pos, arm in enumerate(order, 1):
                jobs.append(
                    {
                        "group": group,
                        "case": case,
                        "arm": "direct" if arm == "D" else arm,
                        "block": block,
                        "pos": pos,
                        "scrape": group == "collect",
                        "physical": group == "physical",
                        "ledger": case == "F" and (group != "overhead" or pos == block),
                    }
                )

    if stage == "smoke":
        add("checks", "F", ["B"])
    elif stage == "split":
        add("origin", "F", ["D", "D"])
        add("repeat", "F", ["BB", "BB"])
        add("main", "F", ["AB", "BA", "BA", "AB"])
        add("physical", "F", ["AB", "BA"])
        add("overhead", "F", ["BB", "BB"])
    elif stage == "final":
        add("main", "F", ["BX", "XB", "XB", "BX"])
        for case in "HW":
            add("main", case, ["BX", "XB"])
        add("collect", "F", ["BX", "XB"])
    else:
        raise ValueError(stage)
    smoke = stage == "smoke"
    warm, seconds, reserve = (0.4, 0.7, 3) if smoke else (1, 3, 5)
    estimate = 2 + len(jobs) * (warm + seconds + 0.55) + reserve
    require(estimate <= BUDGET[stage], "over budget")
    return {
        "stage": stage,
        "jobs": jobs,
        "phase": "L1" if smoke else "L2",
        "warmup": warm,
        "duration": seconds,
        "budget": BUDGET[stage],
        "setup_cleanup_per_window_s": 0.55,
        "prepare_s": 2,
        "reserve_s": reserve,
        "estimate_s": estimate,
        "rule": "F scheduled p99 <=10 ms and (missed + errors)*1000 <= planned; X > 2B twice alerts. H,W both pairs >5% CPU or <-5% RPS or >2x p99.",
    }


def layout_for(meta, job):
    layout = meta["layout"]
    if not job["physical"]:
        return layout
    primary = {}
    for cpu in layout["client"]:
        primary.setdefault(layout["siblings"][str(cpu)], cpu)
    require(len(primary) == 2, "need two physical client cores")
    return {**layout, "client": sorted(primary.values())}


def prepare(stage):
    root = work()
    certs = root / "m8-certs"
    arms = "ABX" if stage == "final" else "AB"
    bins = {a: root / ("kubio-" + a) for a in arms}
    bins.update(
        driver=root / "m22load", rust=root / "origin20-target/release/rust-origin"
    )
    layout = topology()
    prior = json.loads((HERE / "results/m20/manifest.json").read_text())
    sources = [
        HERE / p
        for p in (
            "m22_perf.py",
            "m22load.patch",
            "m22load_test.go",
            "build_m22tools.sh",
            "build_m20tools.sh",
            "m21_perf.py",
            "m20_sample.py",
            "m20.py",
            "m20_counts.py",
            "m20_audit.py",
            "m10_resources.py",
            "m11_cpu.py",
            "m8_server.py",
            "m8.py",
            "products.py",
            "m10.py",
            "m11.py",
            "m14.py",
            "m17.py",
            "experiment.py",
            "m10load/main.go",
            "rust-origin/src/main.rs",
            "rust-origin/Cargo.toml",
            "rust-origin/Cargo.lock",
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
    env = environment(
        {**bins, "caddy": products.binary("caddy")}, layout["allowed"], sources
    )
    require(
        all(env["inputs"][n] == v for n, v in prior["inputs"].items()),
        "upstream tool source drift",
    )
    require(
        len({env["executable"][a]["sha256"] for a in arms}) == len(arms), "same binary"
    )
    require(not os.getenv("M22_LEDGER"), "unexpected ledger environment")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        directory = Path(tmp)
        _, files = configure("K", directory, 18080, 18443, 19000, certs, bins["B"])
        template = normalized(files, directory, 18080, 18443, 19000)
    meta = {
        "env": env,
        "layout": layout,
        "paths": {a: str(p) for a, p in bins.items()},
        "templates": dict.fromkeys(arms, template),
        "certs": {p: products.digest(certs / p) for p in ("ca.pem", "leaf.pem")},
        "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
    }
    return {"schema": "m22", "cfg": plan(stage), "meta": meta}, bins


def run(stage, out, dry):
    start = time.monotonic()
    seal = out.with_suffix(".plan.json")
    require(not out.exists() and out.suffix == ".json", "fresh .json required")
    spec, bins = prepare(stage)
    cfg = spec["cfg"]
    if dry:
        require(not seal.exists(), "already sealed")
        checkpoint(seal, spec)
        print(json.dumps(cfg, indent=2))
        return
    require(json.loads(seal.read_bytes()) == spec, "dry-run missing or inputs changed")
    data = {**spec, "complete": False, "rows": [], "started_utc": stamp()}

    def elapsed():
        return time.monotonic() - start

    cutoff = cfg["budget"] - cfg["reserve_s"]
    require(elapsed() < cutoff, "preparation timeout")
    old = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, cutoff - elapsed())
    try:
        for i, job in enumerate(cfg["jobs"], 1):
            require(
                elapsed() + cfg["warmup"] + cfg["duration"] < cutoff, "time exhausted"
            )
            row = {
                "job": job,
                "start_s": elapsed(),
                "started_utc": stamp(),
                "load": os.getloadavg(),
            }
            data["rows"].append(row)
            with tempfile.TemporaryDirectory(dir=work(), prefix="m22.") as tmp:
                if job["ledger"]:
                    os.environ["M22_LEDGER"] = "ledger.bin"
                try:
                    trial(
                        Path(tmp),
                        row,
                        cfg,
                        bins,
                        {**spec["meta"], "layout": layout_for(spec["meta"], job)},
                    )
                finally:
                    os.environ.pop("M22_LEDGER", None)
                if job["ledger"]:
                    dest = out.with_name(f"{out.stem}-{i:02}.bin.gz")
                    with dest.open("xb") as f:
                        f.write(
                            gzip.compress(
                                (Path(tmp) / "ledger.bin").read_bytes(),
                                compresslevel=1,
                                mtime=0,
                            )
                        )
                    row["ledger"] = {"name": dest.name, "sha256": products.digest(dest)}
            row["elapsed_s"] = elapsed() - row["start_s"]
            row["digest"] = fingerprint(row)
            persist(out, data)
            m = row["metrics"]
            print(
                i,
                job["group"],
                job["arm"],
                m["ok"],
                m["missed"],
                m["p99_ms"],
                m["launch_p99_ms"],
                m["service_p99_ms"],
                flush=True,
            )
        data["complete"] = True
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        data.update(elapsed_s=elapsed(), end_utc=stamp())
        persist(out, data)
    require(elapsed() <= cfg["budget"], "budget")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("stage", choices=BUDGET)
    p.add_argument("out", type=Path)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    with exclusive():
        run(args.stage, args.out.resolve(), args.dry_run)
