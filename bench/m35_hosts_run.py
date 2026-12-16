"""Single bounded M35 role. Data-plane sockets use validated literal endpoints."""

import gzip
import json
import os
import signal
import socket
import struct
import subprocess
import time
from pathlib import Path

import m35_hosts_mix as mix
from m20_counts import check_window
from m22_hosts import (
    MS,
    NS,
    addr,
    check,
    digest,
    probe,
    resources,
    snapshot,
    wait_at,
    write,
)


def handlers(*_):
    raise TimeoutError("role interrupted or over budget")


def exit_code(role, case):
    return -signal.SIGTERM if role == "origin" and case != "S" else 0


def targets(job, role):
    hosts = job["roles"]
    names = (
        (["proxy"] if "proxy" in hosts else ["origin"])
        if role == "client"
        else ["origin"]
    )
    targets = [hosts[name] for name in names]
    if job["case"] == "S" and role == "proxy":
        targets += [
            dict(hosts["origin"], port=hosts["origin"]["second_port"]),
            hosts["auth"],
        ]
    return targets


def service_rtt(src, dest):
    # TCP handshake only. No cookie or synthetic credentials for this probe.
    with socket.create_connection((dest["ip"], dest["port"]), timeout=0.5) as sock:
        check(
            sock.getsockname()[0] == src
            and sock.getpeername() == (dest["ip"], dest["port"]),
            "route mismatch",
        )
        (rtt,) = struct.unpack_from(
            "=I", sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 104), 68
        )
        return {"local": src, "peer": addr(dest), "tcp_srtt_us": rtt, "http_ns": None}


def command(job, role, binary, base, out):
    spec = job["roles"][role]
    cpus = spec["cpus"]
    cmd = ["taskset", "-c", ",".join(map(str, cpus)), binary]
    env = dict(
        os.environ, TOKIO_WORKER_THREADS=str(len(cpus)), GOMAXPROCS=str(len(cpus))
    )
    env.pop("SSLKEYLOGFILE", None)
    env.pop("M22_LEDGER", None)
    if role == "proxy":
        cmd.extend(["run", "-c", "kubio.toml"])
    elif job["case"] == "S":
        cmd.extend(["-B", str(Path(mix.__file__).resolve()), role])
    elif role == "origin":
        env.update(
            M22_BIND=spec["ip"],
            M22_PEER=job["roles"].get("proxy", job["roles"]["client"])["ip"],
        )
        cmd.extend(["-port", str(spec["port"])])
    else:
        target = targets(job, role)[0]
        port = target["port"]
        if job["case"] == "F":
            env["M22_LEDGER"] = str(out / "tickets.bin")
        cmd.extend(
            [
                "-peer",
                target["ip"],
                "-ports",
                f"{port},{port}",
                "-rate",
                str(job["rate"]),
                "-concurrency",
                str(job["connections"]),
                "-warmup",
                "1s",
                "-duration",
                "3s",
            ]
        )
    return cmd, env


def window(job, role, child, row, out):
    spec = job["roles"][role]
    zero = job["start_ns"]
    service = job["case"] == "S"

    def receive():
        line = child.stdout.readline()
        check(line, "expected worker record")
        return json.loads(line)

    def send(cmd):
        child.stdin.write(cmd + b"\n")
        child.stdin.flush()

    if role == "client":
        row["warmup"] = receive()
    elif role != "proxy":
        if service:
            check(receive() == {"event": "ready"}, "service not ready")
        else:
            check(
                child.stdout.readline().decode().strip() == addr(spec),
                "origin listener",
            )
    wait_at(zero - 150 * MS)
    row["live_sha256"] = digest(Path(f"/proc/{child.pid}/exe"))
    check(row["live_sha256"] == spec["sha256"], "binary changed")
    if role == "origin" and not service:
        row["start_stats"] = probe(spec["ip"], spec, True)
    wait_at(zero - 40 * MS, 15)
    row["first"] = snapshot(child, row["identity"])
    if role == "client":
        wait_at(zero, 5)
        row["go"] = time.time_ns()
        send(b"go")
        row["done"] = receive()
        row["done_utc"] = time.time_ns()
        row["metrics"] = receive()
    wait_at(zero + 3060 * MS, 20)
    row["last"] = snapshot(child, row["identity"])
    if role == "origin" and not service:
        row["end_stats"] = probe(spec["ip"], spec, True)
    if role == "client":
        send(b"stop")
        if service:
            row["sse"] = receive()
        check(child.wait(timeout=1) == 0, "client exit")
        if job["case"] == "F":
            path = out / "tickets.bin"
            compressed = out / "tickets.bin.gz"
            with compressed.open("xb") as stream:
                stream.write(gzip.compress(path.read_bytes(), mtime=0))
            row["ledger_sha256"] = digest(compressed)
            path.unlink()
    else:
        wait_at(zero + 3400 * MS)
        if service and role != "proxy":
            send(b"stop")
            row["receipts"] = receive()
            check(child.wait(timeout=1) == 0, "service exit")


def launch(role, base, out, row):
    start = time.monotonic()
    job = row["plan"]
    row.update(started_ns=time.time_ns(), complete=False)
    for name in (signal.SIGALRM, signal.SIGTERM, signal.SIGINT):
        signal.signal(name, handlers)
    signal.alarm(job["cap_s"] - 2)
    try:
        zero = job["start_ns"]
        cmd, env = command(job, role, row["identity"]["binary"], base, out)
        row["argv"] = cmd
        if role in ("client", "proxy"):
            wait_at(zero - (3 if role == "client" else 4) * NS)
            src = job["roles"][role]["ip"]
            row["baseline"] = [
                service_rtt(src, dest) if job["case"] == "S" else probe(src, dest)
                for dest in targets(job, role)
                for _ in range(3)
            ]
            if role == "client":
                wait_at(zero - 1500 * MS)
        with (out / f"{role}.log").open("xb") as log:
            child = subprocess.Popen(
                cmd,
                cwd=base,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log,
            )
            try:
                window(job, role, child, row, out)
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
        check(row["exit"] == exit_code(role, job["case"]), "role exit")
        row["complete"] = True
    finally:
        signal.alarm(0)
        row.update(elapsed_s=time.monotonic() - start, finished_ns=time.time_ns())
        write(out / f"{role}.json", row)


def load(job, rows, out):
    from m22_report import ledger, tails

    c = rows["client"]
    case = job["case"]
    target = targets(job, "client")[0]["port"]
    m = c["metrics"]
    check(
        c["warmup"]["event"] == "ready"
        and m["event"] == "result"
        and check_window(c["warmup"], case, 1, target)
        == check_window(m, case, 3, target)
        and m["gomaxprocs"] == len(job["roles"]["client"]["cpus"])
        and c["done"]["elapsed_ns"] == 3 * NS + m["drain_ns"],
        "generator contract",
    )
    a, b = rows["origin"]["start_stats"], rows["origin"]["end_stats"]
    delta = {
        k: b[k] - a[k]
        for k in ("calls", "h1", "connections", "accepted", "closed", "unused")
    }
    check(
        min(delta.values()) >= 0
        and delta["h1"] == delta["calls"]
        and m["ok"] <= delta["calls"] <= m["started"]
        and b["uri"] == "/api"
        and b["method"] == "GET",
        "origin mismatch",
    )
    check(
        a["parity"]["x-forwarded-for"]
        == (job["roles"]["client"]["ip"] if "proxy" in rows else None),
        "wrong proxy",
    )
    result = {
        k: m[k]
        for k in (
            "ok",
            "rps",
            "planned",
            "started",
            "errors",
            "missed",
            "timeouts",
            "invalid_response",
            "p50_ms",
            "p95_ms",
            "p99_ms",
        )
    }
    result.update(origin=delta, quality=not m["errors"])
    if case == "F":
        path = out / "tickets.bin.gz"
        check(digest(path) == c["ledger_sha256"], "wrong ledger")
        observed = ledger(gzip.decompress(path.read_bytes()), m)
        result.update(
            tails(observed),
            quality=m["p99_ms"] <= 10 and m["errors"] + m["missed"] <= 36,
        )
    return result


def combine(job, out, rows):
    zero = job["start_ns"]
    costs = {}
    for role, row in rows.items():
        cmd, _ = command(job, role, row["identity"]["binary"], None, out)
        # The verifier may live in an independent archive at a different path.
        # The plan pins the invoked worker file by SHA, not by its parent.
        if job["case"] == "S" and role != "proxy":
            check(Path(row["argv"][-2]).name == Path(mix.__file__).name, "worker")
            cmd[-2] = row["argv"][-2]
        check(cmd == row["argv"], "wrong command")
        cost = costs[role] = resources(job["roles"], role, row)
        if role in ("proxy", "client"):
            expected = [addr(d) for d in targets(job, role) for _ in range(3)]
            for dest, s in zip(expected, row["baseline"], strict=True):
                check(
                    (s["local"], s["peer"]) == (job["roles"][role]["ip"], dest)
                    and s["tcp_srtt_us"] > 0
                    and (
                        s["http_ns"] is None if job["case"] == "S" else s["http_ns"] > 0
                    ),
                    "RTT evidence",
                )
            cost["rtt_samples"] = row["baseline"]
    c = rows["client"]
    spent = c["done"]["elapsed_ns"]
    check(
        c["done"]["event"] == "done"
        and abs(c["go"] - zero) < 6 * MS
        and 3 * NS <= spent
        and 0 <= c["done_utc"] - c["go"] - spent < 10 * MS
        and c["done_utc"] < zero + 3020 * MS,
        "unsynchronized window or drain",
    )
    check(
        sorted(p.name for p in out.glob("tickets*"))
        == (["tickets.bin.gz"] if job["case"] == "F" else []),
        "wrong ticket files",
    )
    if job["case"] == "S":
        check(
            c["metrics"]["elapsed_ns"] == spent
            and NS <= c["warmup"]["elapsed_ns"] < 1.2 * NS,
            "service timing",
        )
        result = mix.verify(rows, job["rate"])
    else:
        result = load(job, rows, out)
    for cost in costs.values():
        cost["cpu_us_per_ok"] = cost["cpu_s"] * 1e6 / result["ok"]
    return dict(
        id=job["id"],
        case=job["case"],
        model=job["model"],
        arm=job["arm"],
        drain_ns=spent - 3 * NS,
        costs=costs,
        **result,
    )
