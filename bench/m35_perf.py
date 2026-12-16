"""Fresh loopback-only X/K campaign. No competitor binaries or network discovery."""

import argparse
import json
import os
import platform
import signal
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path

from experiment import checkpoint, digest, exclusive, stamp
from m8 import expire, work
from m8_report import require
from m11_cpu import topology
from m20 import fingerprint, persist
from m20_sample import configure, normalized
from m22_5_perf import one_trial

HERE = Path(__file__).resolve().parent
REVISIONS = dict(
    X="c0d61fb1491a01de53dab57d132568f612535583",
    K="14793b836ff8036c233762d366525988ef97bb4a",
)
ORIGINAL = dict(
    X="03813bc05890a39e41068e758575c3d9b58d40a18a9f5ff609f563c128965015",
    K="dfb8bfc8af80c6a2a521b3c273b6daa892d0fd1ba59ccde81433e466378e467f",
)
SOURCES = """m35_perf.py m22_5_perf.py m21_perf.py m20_sample.py m20.py m8_server.py m8.py
m10.py m10_resources.py m11_cpu.py m11.py m14.py m17.py products.py experiment.py
m10load/main.go build_m22tools.sh m12load.patch m13load.patch m13_dist.patch
m17load.patch m19load.patch m20load.patch m22load.patch rust-origin/Cargo.lock
rust-origin/Cargo.toml rust-origin/src/main.rs m17origin.patch m19origin.patch m20origin.patch""".split()


def job(group, case, arm, block, pos):
    return dict(
        group=group,
        case=case,
        arm=arm,
        block=block,
        pos=pos,
        scrape=False,
        ledger=case == "F",
    )


def plan():
    jobs = []
    for case in "HW":
        jobs.append(job("before", case, "direct", 1, 1))
    for case in "FW":
        jobs.extend(job("repeat", case, "K", 1, i) for i in (1, 2))
    for case in "FWH":
        for i, order in enumerate(("XK", "KX", "KX", "XK"), 1):
            jobs.extend(job("main", case, a, i, j) for j, a in enumerate(order, 1))
    for case in "WH":
        jobs.append(job("after", case, "direct", 1, 1))
    diagnostics = {
        c: [
            job("diagnostic", c, a, 1, i)
            for i, a in enumerate(["direct", "K"] if c == "F" else ["X", "K"], 1)
        ]
        for c in "FWH"
    }
    return dict(
        jobs=jobs,
        diagnostics=diagnostics,
        priority="FWH",
        phase="L2",
        warmup=1,
        duration=3,
        budget=180,
        rules=[
            "F E p99 <=10ms and <=36 failed reservations",
            "3/4 CPU >+5% or verified RPS <-5%, 2/4 p99 >2x, W 4/4 RPS down",
            "first flagged case only: F direct then K, W/H X then K with product and origin cores exchanged",
        ],
        max_intervals=34,
        preparation_s=3,
        overhead_per_interval_s=0.6,
        cleanup_s=6,
        estimate_s=165.4,
    )


def build(root, arm):
    folder = root / arm
    names = ["Cargo.lock", "Cargo.toml", "rust-toolchain.toml"] + [
        str(f.relative_to(folder)) for f in sorted((folder / "src").rglob("*.rs"))
    ]
    hashes = {k: digest(folder / k) for k in names}
    require(
        "access_log: false" in (folder / "src/config.rs").read_text(),
        "access log default",
    )
    return dict(
        commit=REVISIONS[arm],
        source=str(folder),
        inputs=hashes,
        features=tomllib.loads((folder / "Cargo.toml").read_text())["features"][
            "default"
        ],
        release_flags=["--release", "--locked", "--offline"],
        original_sha256=ORIGINAL[arm],
        access_log=False,
    )


def binaries():
    root = work()
    return dict(
        X=Path(os.environ["KUBIO_X"]),
        K=Path(os.environ["KUBIO"]),
        driver=root / "m22load",
        rust=root / "origin20-target/release/rust-origin",
    )


def prepare():
    require(
        not any(
            k in os.environ
            for k in ("M22_LEDGER", "RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS")
        ),
        "unexpected overrides",
    )
    root = work()
    bins = binaries()
    certs = root / "m8-certs"
    layout = topology()
    versions = {
        k: subprocess.check_output(cmd, text=True).strip()
        for k, cmd in {
            "rust": ["rustc", "-Vv"],
            "cargo": ["cargo", "-V"],
            "go": ["go", "version"],
        }.items()
    }
    require(versions["rust"].startswith("rustc 1.100.1 "), "wrong toolchain")
    builds = {a: build(root, a) for a in "XK"}
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp)
        _, files = configure("K", folder, 18080, 18443, 19000, certs, bins["K"])
        template = normalized(files, folder, 18080, 18443, 19000)
    previous = json.loads((HERE / "results/m22_5/main.plan.json").read_text())["meta"]
    prev = previous["templates"]["X"]["kubio.toml"].replace(
        str(Path(previous["paths"]["driver"]).parent / "m8-certs"), str(certs)
    )
    require(template == {"kubio.toml": prev}, "proxy input drift")
    cg = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().strip().split(
        ":"
    )[-1].lstrip("/")
    env = dict(
        kernel=platform.platform(),
        cpu=next(
            x.split(":")[1].strip()
            for x in Path("/proc/cpuinfo").read_text().splitlines()
            if x.startswith("model name")
        ),
        memory_max=(cg / "memory.max").read_text().strip(),
        mem_total_kib=int(Path("/proc/meminfo").read_text().split()[1]),
        versions=versions,
        executable={
            k: dict(bytes=v.stat().st_size, sha256=digest(v)) for k, v in bins.items()
        },
        inputs={k: digest(HERE / k) for k in SOURCES},
        boot_hash=digest("/proc/sys/kernel/random/boot_id"),
    )
    require(
        all(bins[a] == root / a / "target/release/kubio" for a in "XK"),
        "incorrect release paths",
    )
    return dict(
        schema="m35-loopback-1",
        cfg=plan(),
        meta=dict(
            layout=layout,
            env=env,
            builds=builds,
            paths={k: str(v) for k, v in bins.items()},
            templates=dict.fromkeys("XK", template),
            test_certs={p: digest(certs / p) for p in ("ca.pem", "leaf.pem")},
        ),
    )


def placement(meta, j):
    if j["group"] != "diagnostic" or j["case"] == "F":
        return meta
    l = meta["layout"]
    return {**meta, "layout": dict(l, origin=l["product"], product=l["origin"])}


def diagnostic(rows):
    # Decision uses raw counters before any report is generated.
    for c in "FWH":
        pairs = [
            r for r in rows if r["job"]["case"] == c and r["job"]["group"] == "main"
        ]
        rps = cost = tail = direction = 0
        for i in range(0, 8, 2):
            a, b = sorted(pairs[i : i + 2], key=lambda r: r["job"]["arm"], reverse=True)

            def cpu(r):
                return r["resources"]["servers"][0]["cpu_s"] / r["metrics"]["ok"]

            x, k = a["metrics"], b["metrics"]
            if any(
                m["errors"] or (c == "F" and (m["missed"] > 36 or m["p99_ms"] > 10))
                for m in [x, k]
            ):
                return c
            cost += cpu(b) > cpu(a) * 1.05
            rps += k["rps"] < x["rps"] * 0.95
            direction += k["rps"] < x["rps"]
            tail += k["p99_ms"] > 2 * x["p99_ms"]
        if cost >= 3 or rps >= 3 or tail >= 2 or (c == "W" and direction == 4):
            return c


def run(out, dry):
    start = time.monotonic()
    spec = prepare()
    cfg = spec["cfg"]
    seal = out.with_suffix(".plan.json")
    require(
        not out.exists() and not list(out.parent.glob(out.stem + "-*.bin.gz")),
        "new output required",
    )
    if dry:
        require(not seal.exists(), "plan already exists")
        checkpoint(seal, spec)
        print(
            "32 windows + up to 2 diagnostics, including preparation/cleanup",
            cfg["estimate_s"],
            "s / 180s",
        )
        return
    require(json.loads(seal.read_bytes()) == spec, "missing dry-run or input drift")
    bins = binaries()
    data = dict(**spec, complete=False, rows=[], started_utc=stamp())
    old = signal.signal(signal.SIGALRM, expire)

    def elapsed():
        return time.monotonic() - start

    def once(j):
        require(elapsed() + 5 < 172, "stage deadline")
        row = dict(job=j, start_s=elapsed(), started_utc=stamp(), load=os.getloadavg())
        rows = data["rows"]
        rows.append(row)
        one_trial(out, len(rows), row, cfg, bins, placement(spec["meta"], j))
        row["elapsed_s"] = elapsed() - row["start_s"]
        row["digest"] = fingerprint(row)
        persist(out, data)
        m = row["metrics"]
        print(
            len(rows),
            j["group"],
            j["case"],
            j["arm"],
            m["ok"],
            m["errors"],
            m["missed"],
            m["p99_ms"],
            flush=True,
        )

    try:
        signal.setitimer(signal.ITIMER_REAL, 172 - elapsed())
        for j in cfg["jobs"]:
            once(j)
        reason = data["flag"] = diagnostic(data["rows"])
        if reason and elapsed() + 10 < 172:
            for j in cfg["diagnostics"][reason]:
                once(j)
        elif reason:
            data["omitted"] = "insufficient time"
        data["complete"] = True
    except BaseException as e:
        data["interrupted"] = type(e).__name__
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        data.update(elapsed_s=elapsed(), end_utc=stamp())
        persist(out, data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    with exclusive():
        run(args.output.resolve(), args.dry_run)
