"""M36 fresh isolated L2 runs. Keep the M35 driver, origin, CPU windows and inputs."""

import argparse
import gzip
import hashlib
import json
import os
import platform
import select
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from experiment import checkpoint, digest, exclusive, stamp
from m8 import expire, work
from m8_report import require
from m8_server import DATA, IP, get, ports, process
from m10_resources import LIMITS, Monitor, _members, _update
from m11 import observed
from m11_cpu import ticks, topology, usage
from m14 import origin_for
from m17 import delta, observe_origin
from m20 import fingerprint, persist
from m20_sample import command, configure, identity, normalized, throttle
from m35_perf import HERE, SOURCES, build, job
from m36_memory import snapshot

LIMIT = 165
INPUTS = [*SOURCES, "m35_perf.py", "m36_perf.py", "m36_memory.py"]


def plan():
    jobs = []
    for case in "FW":
        jobs.extend(job("repeat", case, "K", 1, i) for i in (1, 2))
    for case in "FWH":
        for block, order in enumerate(("KB", "BK", "BK", "KB"), 1):
            jobs.extend(job("main", case, a, block, i) for i, a in enumerate(order, 1))
    for case, arms in (("H", "XK"), ("W", "KX")):
        jobs.extend(job("historical", case, a, 1, i) for i, a in enumerate(arms, 1))
    return {
        "phase": "L2",
        "budget": LIMIT,
        "warmup": 1,
        "duration": 3,
        "sample_ms": 200,
        "stop_client_idle_ms": 50,
        "estimate_s": 3 + 32 * 4.75 + 7,
        "jobs": jobs,
        "memory": "peak total PSS sampled within [go,go+3s); median of same window; M35 peak includes pre-go + post-drain samples",
        "gates": [
            "stop if >=3/4 pairs CPU/ok >+5%, RPS <-5%, score PSS >+5%",
            "hold if >=2/4 E p99 >2x, W RPS down 4/4, F E p99 >10ms or failures+missed>36, any response/transport error",
            "repeat K/K separate; X/K diagnostic only, never included in B decision",
        ],
    }


def private_path(path):
    return hashlib.sha256(path.encode()).hexdigest()


def clean(record):
    # Keep the exact relative paths and config text within the disposable root.
    s = json.dumps(record, allow_nan=False).replace(str(work()), "$WORK")
    require("/home/" not in s, "unexpected private path")
    return json.loads(s)


def hide_lineage(limits):
    for level in limits["lineage"]:
        level["path"] = private_path(level["path"])


def prepare():
    require(
        not any(
            k in os.environ
            for k in ("M22_LEDGER", "RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS")
        ),
        "compiler or ledger override",
    )
    root = work()
    bins = {a: root / a / "target/release/kubio" for a in "XKB"}
    bins.update(
        driver=root / "m22load", rust=root / "origin20-target/release/rust-origin"
    )
    layout = topology()
    hide_lineage(layout["cgroup"])
    builds = {a: build(root, a) for a in "XK"}
    files = builds["K"]["inputs"]
    keys = {"Cargo.toml", "Cargo.lock", "rust-toolchain.toml"} | {
        str(f.relative_to(root / "B")) for f in (root / "B/src").rglob("*.rs")
    }
    builds["B"] = {
        "source": str(root / "B"),
        "inputs": {name: digest(root / "B" / name) for name in sorted(keys)},
    }
    for name in ("Cargo.toml", "Cargo.lock", "rust-toolchain.toml"):
        require(
            files[name] == builds["B"]["inputs"][name], "changed build input " + name
        )
    require(
        files != builds["B"]["inputs"]
        and "access_log: false" in (root / "B/src/config.rs").read_text(),
        "candidate missing or log default",
    )
    versions = {
        k: subprocess.check_output(cmd, text=True).strip()
        for k, cmd in {
            "rust": ["rustc", "-Vv"],
            "cargo": ["cargo", "-V"],
            "go": ["go", "version"],
        }.items()
    }
    require(versions["rust"].startswith("rustc 1.100.1 "), "compiler")
    exe = {a: {"bytes": p.stat().st_size, "sha256": digest(p)} for a, p in bins.items()}
    require(
        len({v["sha256"] for v in exe.values()}) == len(bins)
        and all(p == p.resolve() for p in bins.values()),
        "aliased binaries",
    )
    certs = root / "m8-certs"
    require((certs / "leaf.key").is_file(), "local certificate fixture")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp)
        _, raw = configure("K", folder, 18080, 18443, 19000, certs, bins["K"])
        template = normalized(raw, folder, 18080, 18443, 19000)
    old = json.loads((HERE / "results/m35/perf.plan.json").read_bytes())["meta"]
    old_root = str(Path(old["paths"]["driver"]).parent)
    require(
        old["templates"]["K"]["kubio.toml"].replace(old_root, str(root))
        == template["kubio.toml"],
        "M35 input changed",
    )
    meta = {
        "env": {
            "versions": versions,
            "kernel": platform.platform(),
            "boot_hash": digest("/proc/sys/kernel/random/boot_id"),
            "executable": exe,
            "inputs": {f: digest(HERE / f) for f in INPUTS},
        },
        "layout": layout,
        "builds": builds,
        "paths": {k: str(v) for k, v in bins.items()},
        "templates": dict.fromkeys("XKB", template),
        "test_certs": {p: digest(certs / p) for p in ("ca.pem", "leaf.pem")},
    }
    return {"schema": "m36-perf/1", "cfg": plan(), "meta": meta}, bins


def peers(exe):
    # Count same-inode running copies visible to this account. No PID paths retained.
    count = 0
    for proc in Path("/proc").iterdir():
        if proc.name.isdecimal():
            try:
                count += os.path.samefile(proc / "exe", exe)
            except (PermissionError, FileNotFoundError, ProcessLookupError):
                pass
    return count


class Series(Monitor):
    """Single smaps_rollup per role per tick for both M35 and M36 accounting."""

    def __init__(self, roles, client):
        super().__init__(roles, client)
        self.frames = []

    def _sample(self):
        frame = {}
        for role, (pid,) in self.roles.items():
            require(_members(self.scopes[pid]) == self.members[pid], "scope changed")
            s = frame[role] = snapshot(pid, "monitor")
            require(s["start"] == self.members[pid][pid], "PID recycled")
            vals = [
                {
                    "memory_kib": (s["cgroup"]["current"] + 1023) // 1024,
                    "rss_kib": s["rss"],
                    "pss_kib": s["pss"],
                    "fds": s["fd"],
                }
            ]
            _update(self.peaks[pid], vals)
            _update(self.total[role], vals)
            require(self.total[role]["memory_kib"] <= LIMITS[role], "memory budget")
        self.samples += 1
        self.frames.append(frame)


def classify(point, window):
    # Driver starts after go, finishes before receive. Count only the
    # intersection of every possible 3-second score interval.
    t = point["t_ns"]
    if t < window["sent"]:
        return "armed"
    if t < window["received"] - window["elapsed"]:
        return "start_edge"
    if point["end_ns"] < window["sent"] + 3_000_000_000:
        return "score"
    if t < window["received"]:
        return "end_edge"
    return "drained"


def measure(folder, row, cfg, driver, proxy, backend, origin, layout):
    cmd = row["driver_command"] = command(
        driver, row["target"], cfg, row["job"]["case"], work() / "m8-certs"
    )
    fifo = folder / "commands"
    os.mkfifo(fifo, mode=0o600)
    initial = observe_origin(row, origin, "initial")
    roles = {"servers": [proxy.pid], "origin": [backend.pid]}
    with (
        fifo.open("rb+", buffering=0) as signals,
        process(
            ["bash", "-c", 'exec "$@" < commands', "driver", *cmd],
            folder,
            layout["client"],
            True,
        ) as client,
    ):

        def receive(event):
            line = client.stdout.readline()
            require(bool(line), "missing generator event")
            payload = json.loads(line)
            require(payload["event"] == event, "generator protocol")
            return payload

        row["warming"] = []
        while not select.select([client.stdout], [], [], 0.2)[0]:
            row["warming"].append(snapshot(proxy.pid, "warmup"))
        row["warmup"] = receive("ready")
        row["client"] = {
            **identity(client.pid, driver),
            "info": observed(client.pid, layout["client"]),
        }
        row["warmup_origin"] = delta(initial, observe_origin(row, origin, "warm"))
        roles["client"] = [client.pid]
        monitor = Series(roles, client)
        try:
            monitor.start()
            before = observe_origin(row, origin, "before")
            first = ticks(layout["allowed"])
            row["throttle_before"] = throttle(monitor)
            monitor.begin()
            sent = time.monotonic_ns()
            signals.write(b"go\n")
            done = receive("done")
            received = time.monotonic_ns()
            monitor.end()
            row["throttle_after"] = throttle(monitor)
            last = ticks(layout["allowed"])
            window = row["window_ns"] = {
                "elapsed": done["elapsed_ns"],
                "external": received - sent,
                "sent": sent,
                "received": received,
            }
            row["host"] = {"first": first, "last": last, "busy_pct": usage(first, last)}
            row["metrics"] = receive("result")
            row["resources"] = monitor.finish()
        finally:
            monitor.close()
        row["upstream"] = delta(before, observe_origin(row, origin, "after"))
        row["frames"] = monitor.frames
        for point in monitor.frames:
            for s in point.values():
                s["phase"] = classify(s, window)
        row["score_anchor"] = max(
            (r["servers"] for r in monitor.frames if r["servers"]["phase"] == "score"),
            key=lambda item: item["pss"],
        )
        for role, p in (
            ("client", "client"),
            ("servers", "server"),
            ("origin", "origin"),
        ):
            (item,) = row["resources"][role]
            path = item["cgroup"].removeprefix("/sys/fs/cgroup")
            item["cgroup"] = private_path("0::" + path + "\n")
            hide_lineage(row[p]["info"]["limits"])
        signals.write(b"stop\n")
        require(client.wait(timeout=2) == 0, "load exit")


def trial(folder, row, cfg, bins, meta):
    layout = meta["layout"]
    arm = row["job"]["arm"]
    exe = bins[arm]
    row["other_copies"] = peers(exe)
    with origin_for(folder, row, bins, layout) as (backend, origin):
        row["origin"].update(identity(backend.pid, bins["rust"]))
        http, https = ports(2)
        cmd, files = configure(
            "K", folder, http, https, origin, work() / "m8-certs", exe
        )
        require(
            normalized(files, folder, http, https, origin) == meta["templates"][arm],
            "template drift",
        )
        row.update(
            http=http,
            https=https,
            command=cmd,
            files=files,
            folder=str(folder),
            target=http,
        )
        row["launch_ns"] = time.monotonic_ns()
        with process(cmd, folder, layout["product"], True) as proxy:
            deadline = time.monotonic() + 3
            while True:
                try:
                    with socket.create_connection((IP, http), timeout=0.25):
                        break
                except ConnectionRefusedError:
                    require(
                        proxy.poll() is None and time.monotonic() < deadline,
                        "listener start",
                    )
                    time.sleep(0.001)
            row["listening_ns"] = time.monotonic_ns()
            row["server"] = {
                **identity(proxy.pid, exe),
                "info": observed(proxy.pid, layout["product"]),
            }
            row["bound"] = snapshot(proxy.pid, "listening")
            row["request_ns"] = time.monotonic_ns()
            require(get(http, "/api") == (200, DATA), "first response")
            row["success_ns"] = time.monotonic_ns()
            row["first"] = s = snapshot(proxy.pid, "first")
            row["idle"] = {
                "pss_kib": s["pss"],
                "rss_kib": s["rss"],
                "fds": s["fd"],
                "memory_kib": (s["cgroup"]["current"] + 1023) // 1024,
            }
            measure(folder, row, cfg, bins["driver"], proxy, backend, origin, layout)
            time.sleep(cfg["stop_client_idle_ms"] / 1000)
            row["quiet"] = snapshot(proxy.pid, "idle")
            row["copies_at_exit"] = peers(exe)
        row["exit"] = proxy.returncode
    pids = sorted(
        pid
        for role in ("servers", "client", "origin")
        for pid in row["resources"][role][0]["members"]
    )
    require(all(not Path(f"/proc/{p}").exists() for p in pids), "child not reaped")
    row["reaped"] = pids


def once(out, index, row, spec, bins):
    with tempfile.TemporaryDirectory(dir=work(), prefix="p36.") as tmp:
        folder = Path(tmp)
        fixed = row["job"]["ledger"]
        if fixed:
            os.environ["M22_LEDGER"] = "ledger.bin"
        try:
            trial(folder, row, spec["cfg"], bins, spec["meta"])
        finally:
            os.environ.pop("M22_LEDGER", None)
        if fixed:
            dest = out.with_name(f"perf-{index:02}.bin.gz")
            with dest.open("xb") as f:
                f.write(
                    gzip.compress(
                        (folder / "ledger.bin").read_bytes(), compresslevel=1, mtime=0
                    )
                )
            row["ledger"] = {"name": dest.name, "sha256": digest(dest)}
    row["elapsed_s"] = time.monotonic() - row["start_mono"]
    row.pop("start_mono")
    saved = clean(row)
    saved["digest"] = fingerprint(saved)
    return saved


def run(out, dry):
    start = time.monotonic()
    require(
        out.name == "perf.json"
        and not out.exists()
        and not list(out.parent.glob("perf-*.bin.gz")),
        "use fresh perf.json",
    )
    spec, bins = prepare()
    data = clean(spec)
    seal = out.with_suffix(".plan.json")
    if dry:
        require(not seal.exists(), "new plan required")
        checkpoint(seal, data)
        print("M36 32 x (1+3s), including overhead", plan()["estimate_s"], "/ 165s")
        return
    require(json.loads(seal.read_bytes()) == data, "dry-run seal changed")
    old = signal.signal(signal.SIGALRM, expire)
    data.update(complete=False, rows=[], started_utc=stamp())
    try:
        signal.setitimer(
            signal.ITIMER_REAL, max(0.001, LIMIT - 7 - (time.monotonic() - start))
        )
        for index, j in enumerate(spec["cfg"]["jobs"], 1):
            now = time.monotonic()
            require(now - start + 4.8 < LIMIT - 7, "L2 time")
            row = {
                "job": j,
                "start_s": now - start,
                "start_mono": now,
                "started_utc": stamp(),
                "load": os.getloadavg(),
            }
            result = once(out, index, row, spec, bins)
            data["rows"].append(result)
            persist(out, data)
            m = result["metrics"]
            print(
                index,
                j["group"],
                j["case"],
                j["arm"],
                m["ok"],
                m["errors"],
                m["missed"],
                m["p99_ms"],
                flush=True,
            )
        data["complete"] = True
    except BaseException as exc:
        data["interrupted"] = type(exc).__name__
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        data.update(elapsed_s=time.monotonic() - start, end_utc=stamp())
        persist(out, data)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    with exclusive():
        run(args.output.resolve(), args.dry_run)
