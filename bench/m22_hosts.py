"""Future, manually coordinated M22 window on isolated Linux hosts. See docs/m22-hosts.md."""

import argparse
import datetime
import hashlib
import http.client
import ipaddress
import json
import os
import re
import signal
import socket
import struct
import subprocess
import tempfile
import time
from pathlib import Path

import m10_resources as proc
from m11_cpu import CPU, _expand, limits, ticks, usage
from m20_counts import check_window

BLOCKS = [
    ipaddress.ip_network(v) for v in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
]
NS = 10**9
MS = 10**6
BOOT = Path("/proc/sys/kernel/random/boot_id")
BODY = b"0123456789abcdef" * 64


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def write(path, item):
    with path.open("x") as f:
        print(json.dumps(item, indent=2), file=f)


def roles(m):
    return (
        ("origin", "client") if m["arm"] == "direct" else ("origin", "proxy", "client")
    )


def endpoint(m, role):
    return "proxy" if role == "client" and "proxy" in roles(m) else "origin"


def addr(spec):
    return f"{spec['ip']}:{spec['port']}"


def config(m):
    return f'''[server]
http_listen = "{addr(m["proxy"])}"
access_log = false
[server.limits]
connections = 2048
requests = 2048
log_buffer = 1024
[upstream.api]
targets = ["http://{addr(m["origin"])}"]
max_idle = 32
max_in_flight = 128
max_queue = 0
connect_timeout_ms = 3000
header_timeout_ms = 30000
idle_timeout_ms = 30000
retries = 0
[[site]]
host = "manual.test"
tls = "off"
[[site.route]]
path_prefix = "/api"
upstream = "api"
'''


def plan(m):
    check(m["arm"] in ("A", "B", "X", "direct"), "arm")
    check(re.fullmatch("[a-zA-Z0-9_-]{6,48}", m["run"]), "trial name")
    check(0 < m["clock_uncertainty_ms"] <= 2, "verify clock uncertainty before use")
    utc = datetime.datetime.strptime(m["window_utc"], "%Y-%m-%dT%H:%M:%SZ")
    for name in roles(m):
        host = m[name]
        check(
            isinstance(host["ip"], str)
            and any(ipaddress.IPv4Address(host["ip"]) in block for block in BLOCKS),
            "RFC1918 only",
        )
        for key in ["sha256", "boot_sha256"]:
            check(re.fullmatch("[a-f0-9]{64}", host[key]), key)
        if name != "client":
            check(type(host["port"]) is int and 1024 <= host["port"] <= 65535, "port")
            for key in ("ip", "boot_sha256"):
                check(host[key] != m["client"][key], "separate the generator")
        cpus = host["cpus"]
        check(
            len(cpus) == len(set(cpus)) == (4 if name == "client" else 2)
            and all(type(i) is int and i >= 0 for i in cpus),
            "CPU assignment",
        )
    if "proxy" in roles(m):
        a, b = m["origin"], m["proxy"]
        same = a["ip"] == b["ip"]
        check(
            same == (a["boot_sha256"] == b["boot_sha256"]), "inconsistent server host"
        )
        if same:
            check(
                a["port"] != b["port"] and set(a["cpus"]).isdisjoint(b["cpus"]),
                "server overlap",
            )
    return {
        "manifest": m,
        "inputs": {
            name: digest(Path(__file__).with_name(name))
            for name in (
                "m22_hosts.py",
                "m22bind.patch",
                "m22load.patch",
                "m11_cpu.py",
                "m10_resources.py",
                "m20_counts.py",
                "m22_report.py",
            )
        },
        "roles": list(roles(m)),
        "start_ns": int(utc.replace(tzinfo=datetime.UTC).timestamp()) * NS,
        "setup_max_s": 18,
        "warmup_s": 1,
        "warmup_in_setup": True,
        "measure_s": 3,
        "close_s": 2,
        "reserve_s": 2,
        "cap_s": 25,
        "rate": 12000,
        "connections": 32,
        "proxy_toml": config(m) if "proxy" in roles(m) else None,
    }


def identify(m, role, binary):
    check(role in roles(m), "unexpected role")
    spec = m[role]
    check(digest(BOOT) == spec["boot_sha256"], "host boot ID")
    check(digest(binary) == spec["sha256"] and os.access(binary, os.X_OK), "binary")
    check(set(spec["cpus"]) <= os.sched_getaffinity(0), "affinity unavailable")
    families = [
        sorted(
            _expand((CPU / f"cpu{i}/topology/thread_siblings_list").read_text().strip())
        )
        for i in spec["cpus"]
    ]
    check(
        len(set(map(tuple, families))) == len(families), "use different physical cores"
    )
    if (
        role != "client"
        and "proxy" in roles(m)
        and m["origin"]["ip"] == m["proxy"]["ip"]
    ):
        other = m["proxy" if role == "origin" else "origin"]["cpus"]
        check(all(set(f).isdisjoint(other) for f in families), "shared SMT")
    return {
        "role": role,
        "host": spec,
        "sibling_groups": families,
        "limits": limits(os.getpid()),
        "kernel": os.uname().release,
        "binary": str(binary),
        "hz": os.sysconf("SC_CLK_TCK"),
    }


def probe(src, dest, stats=False):
    # Linux TCP_INFO.tcpi_rtt is the kernel's smoothed RTT in microseconds.
    conn = http.client.HTTPConnection(dest["ip"], dest["port"], timeout=0.3)
    try:
        conn.connect()
        sock = conn.sock
        local, peer = sock.getsockname()[0], sock.getpeername()
        check(local == src and peer == (dest["ip"], dest["port"]), "route mismatch")
        start = time.monotonic_ns()
        conn.request(
            "GET",
            "/__stats" if stats else "/api?parity",
            headers={"Host": "manual.test"},
        )
        res = conn.getresponse()
        body = res.read(65536)
        elapsed = time.monotonic_ns() - start
        check(res.status == 200 and (stats or body == BODY), "fixture probe")
        if stats:
            return json.loads(body)
        (rtt,) = struct.unpack_from(
            "=I", sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 104), 68
        )
        return {
            "local": local,
            "peer": addr(dest),
            "tcp_srtt_us": rtt,
            "http_ns": elapsed,
        }
    finally:
        conn.close()


def snapshot(child, ident):
    check(child.poll() is None, "early process exit")
    path = Path("/proc") / str(child.pid)
    threads = proc._threads([child.pid])
    stat = proc._stat(path)
    return {
        "mono": time.monotonic_ns(),
        "utc": time.time_ns(),
        "user_system_ticks": int(stat[11]) + int(stat[12]),
        "threads": threads,
        "start": int(stat[19]),
        "pid": child.pid,
        "clock_ticks": ticks(set().union(*ident["sibling_groups"])),
    }


def wait_at(target, tolerance_ms=100):
    time.sleep(max(0, (target - time.time_ns()) / NS))
    check(
        abs(time.time_ns() - target) <= tolerance_ms * MS, "missed coordinated window"
    )


def trial(m, ident, base, out, row):
    role = ident["role"]
    spec = m[role]
    dest = m[endpoint(m, role)]
    zero = row["plan"]["start_ns"]
    cpus = spec["cpus"]
    env = dict(
        os.environ, TOKIO_WORKER_THREADS=str(len(cpus)), GOMAXPROCS=str(len(cpus))
    )
    cmd = ["taskset", "-c", ",".join(map(str, cpus)), ident["binary"]]
    if role == "origin":
        env.update(
            M22_BIND=spec["ip"],
            M22_PEER=m["proxy" if "proxy" in roles(m) else "client"]["ip"],
        )
        cmd.extend(["-port", str(spec["port"])])
    else:
        wait_at(zero - (4 if role == "proxy" else 3) * NS)
        row["baseline"] = [probe(spec["ip"], dest) for _ in range(3)]
        if role == "client":
            wait_at(zero - 1500 * MS)
            port = dest["port"]
            env["M22_LEDGER"] = str(out / "tickets.bin")
            cmd.extend(
                [
                    "-peer",
                    dest["ip"],
                    "-ports",
                    f"{port},{port}",
                    "-rate",
                    "12000",
                    "-concurrency",
                    "32",
                    "-warmup",
                    "1s",
                    "-duration",
                    "3s",
                ]
            )
        else:
            (base / "kubio.toml").write_text(config(m))
            cmd.extend(["run", "-c", "kubio.toml"])
    row["argv"] = cmd
    with (out / f"{role}.log").open("xb") as log:
        child = subprocess.Popen(
            cmd,
            env=env,
            cwd=base,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log,
        )
        try:
            if role == "client":
                row["warmup"] = json.loads(child.stdout.readline())
            elif role == "origin":
                check(
                    child.stdout.readline().decode().strip() == addr(spec),
                    "origin address",
                )
            wait_at(zero - 150 * MS)
            check(digest(Path(f"/proc/{child.pid}/exe")) == spec["sha256"], "live exe")
            if role == "origin":
                row["start_stats"] = probe(spec["ip"], spec, True)
            wait_at(zero - 40 * MS, 15)
            row["first"] = snapshot(child, ident)
            if role == "client":
                wait_at(zero, 5)
                row["go"] = time.time_ns()
                child.stdin.write(b"go\n")
                child.stdin.flush()
                row["done"] = json.loads(child.stdout.readline())
                row["done_utc"] = time.time_ns()
                row["metrics"] = json.loads(child.stdout.readline())
            wait_at(zero + 3060 * MS, 20)
            row["last"] = snapshot(child, ident)
            if role == "origin":
                row["end_stats"] = probe(spec["ip"], spec, True)
            if role == "client":
                child.stdin.write(b"stop\n")
                child.stdin.flush()
                check(child.wait(timeout=1) == 0, "driver exit")
                row["ledger_sha256"] = digest(out / "tickets.bin")
            else:
                wait_at(zero + 3400 * MS)
        finally:
            if child.poll() is None:
                child.terminate()
            try:
                child.wait(timeout=0.8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            child.stdin.close()
            child.stdout.close()
            row["exit"] = child.returncode
    check(row["exit"] == (-signal.SIGTERM if role == "origin" else 0), "exit code")


def resources(m, role, row):
    first, last = row["first"], row["last"]
    ident = row["identity"]
    zero = row["plan"]["start_ns"]
    check(ident["role"] == role and ident["host"] == m[role], "host evidence")
    check(
        (first["pid"], first["start"]) == (last["pid"], last["start"]),
        "process changed",
    )
    check(
        -60 * MS < first["utc"] - zero < -10 * MS
        and 3030 * MS < last["utc"] - zero < 3090 * MS,
        "CPU measurement not aligned",
    )
    elapsed = last["mono"] - first["mono"]
    check(
        elapsed > 0 and abs(last["utc"] - first["utc"] - elapsed) <= 2 * MS,
        "wall clock stepped",
    )
    for snap in first, last:
        check(
            snap["threads"]
            and all(
                t["affinity"] == sorted(m[role]["cpus"]) and t["pid"] == snap["pid"]
                for t in snap["threads"].values()
            ),
            "task affinity",
        )
    sched = proc._thread_delta(first["threads"], last["threads"])
    cpu = (last["user_system_ticks"] - first["user_system_ticks"]) / ident["hz"]
    check(cpu >= 0 and sched["threads"], "invalid accounting")
    return {
        "cpu_s": cpu,
        "snapshot_s": elapsed / NS,
        "cpu_busy_pct": usage(first["clock_ticks"], last["clock_ticks"]),
        "matched_wait_ns": sum(t["runqueue_ns"] for t in sched["threads"]),
        "new_tasks": sched["threads_started"],
        "retired_tasks": sched["threads_exited"],
    }


def merge(m, out):
    from m22_report import ledger, tails

    spec = plan(m)
    rows = {}
    costs = {}
    for role in roles(m):
        row = rows[role] = json.loads((out / f"{role}.json").read_text())
        seal = json.loads((out / f"{role}.plan.json").read_text())
        check(
            row["complete"]
            and row["exit"] == (-signal.SIGTERM if role == "origin" else 0)
            and row["plan"] == seal["plan"] == spec
            and row["identity"] == seal["identity"]
            and 3 < row["elapsed_s"] <= spec["cap_s"],
            "mixed trials",
        )
        costs[role] = resources(m, role, row)
        if role != "origin":
            rtts = row["baseline"]
            check(
                len(rtts) == 3
                and all(
                    v["local"] == m[role]["ip"]
                    and v["peer"] == addr(m[endpoint(m, role)])
                    and v["tcp_srtt_us"] > 0
                    and v["http_ns"] > 0
                    for v in rtts
                ),
                "RTT baseline or peer",
            )
            costs[role]["baseline"] = rtts
    client = rows["client"]
    metrics = client["metrics"]
    target = m[endpoint(m, "client")]["port"]
    check(
        client["warmup"]["event"] == "ready"
        and metrics["event"] == "result"
        and check_window(client["warmup"], "F", 1, target)
        == check_window(metrics, "F", 3, target)
        and metrics["gomaxprocs"] == len(m["client"]["cpus"]),
        "generator contract",
    )
    check(
        client["done"]["event"] == "done"
        and client["done"]["elapsed_ns"] == 3 * NS + metrics["drain_ns"]
        and abs(client["go"] - spec["start_ns"]) < 6 * MS
        and 0
        <= client["done_utc"] - client["go"] - client["done"]["elapsed_ns"]
        < 10 * MS
        and client["done_utc"] < spec["start_ns"] + 3020 * MS,
        "driver timing outside snapshots",
    )
    origin = rows["origin"]
    a, b = origin["start_stats"], origin["end_stats"]
    delta = {key: b[key] - a[key] for key in ("calls", "h1", "connections", "accepted")}
    check(
        min(delta.values()) >= 0
        and delta["h1"] == delta["calls"]
        and metrics["ok"] <= delta["calls"] <= metrics["started"]
        and b["uri"] == "/api"
        and b["method"] == "GET",
        "origin ledger",
    )
    expected = m["client"]["ip"] if "proxy" in rows else None
    check(a["parity"]["x-forwarded-for"] == expected, "forwarding path")
    file = out / "tickets.bin"
    check(
        file.stat().st_size == 36000 * 32 and digest(file) == client["ledger_sha256"],
        "ledger identity",
    )
    successes = ledger(file.read_bytes(), metrics)
    for cost in costs.values():
        cost["cpu_us_per_ok"] = 1e6 * cost["cpu_s"] / len(successes)
    return dict(
        run=m["run"],
        arm=m["arm"],
        resources=costs,
        origin_delta=delta,
        ok=len(successes),
        errors=metrics["errors"],
        missed=metrics["missed"],
        **tails(successes),
        launch_p99_ms=metrics["launch_p99_ms"],
        service_p99_ms=metrics["service_p99_ms"],
        p99_ms=metrics["p99_ms"],
        quality=metrics["p99_ms"] <= 10 and metrics["errors"] + metrics["missed"] <= 36,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--role", choices=("origin", "proxy", "client"))
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--out", type=Path)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--dry-run", action="store_true")
    group.add_argument("--execute-id")
    group.add_argument("--merge", type=Path)
    args = parser.parse_args()
    m = json.loads(args.manifest.read_text())
    spec = plan(m)
    if args.dry_run and not args.role:
        print(json.dumps(spec, indent=2))
        return
    check(
        m["approved"] is True and m["run"] != "example-only",
        "isolated test manifest required",
    )
    if args.merge:
        print(json.dumps(merge(m, args.merge), indent=2))
        return
    check(args.role and args.binary and args.out, "--role --binary --out required")
    role = args.role
    out = args.out.resolve()
    ident = identify(m, role, args.binary.resolve())
    seal = out / f"{role}.plan.json"
    evidence = out / f"{role}.json"
    record = {"plan": spec, "identity": ident}
    if args.dry_run:
        out.mkdir(exist_ok=True)
        write(seal, record)
        print(json.dumps(spec, indent=2))
        return
    check(
        args.execute_id == m["run"] and record == json.loads(seal.read_text()),
        "repeat dry-run on new inputs",
    )
    check(
        not evidence.exists() and not (out / f"{role}.log").exists(),
        "fresh destination required",
    )
    check(
        5.5 * NS <= spec["start_ns"] - time.time_ns() <= 18 * NS,
        "launch 6..18 s before window",
    )

    def expire(*_):
        raise TimeoutError("role deadline")

    start = time.monotonic()
    signal.signal(signal.SIGALRM, expire)
    signal.alarm(spec["cap_s"] - 2)
    record["complete"] = False
    try:
        with tempfile.TemporaryDirectory(
            dir=os.environ["KUBIO_WORK"], prefix="mh."
        ) as tmp:
            trial(m, ident, Path(tmp), out, record)
        record["complete"] = True
    finally:
        signal.alarm(0)
        record["elapsed_s"] = time.monotonic() - start
        write(evidence, record)


if __name__ == "__main__":
    main()
