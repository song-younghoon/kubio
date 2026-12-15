"""Run via connections.py --capacity. Verify the result via capacity.py FILE."""
import argparse
from scope import LEGACY
import contextlib
import http.client
import json
import math
import os
from pathlib import Path
import platform
import resource
import select
import signal
import subprocess
import tempfile
import time
import traceback

import h2
import h2.exceptions

from connections import (CLOCK, HOST, IP, PER_H2_SOCKET, Multiplex, config, connect, context,
                         cpu, get, openssl, ports, probe, rss, socket_info, verify)
from experiment import checkpoint, environment, exclusive, passed, restore, stamp
from run import DATA, EXE_SHA, HERE, TYPE, process, sha

STEPS = [512, 1024, 2048, 4096, 8192, 10000]
BOUNDARY = {"h1_idle": [2016, 2048], "h1_active": [992, 1024],
            "tls_idle": [2016, 2048], "h2_streams": [992, 1024, 2016, 2048]}
RSS_KIB = {k: v * 1024 for k, v in dict(server=1536, holder=1024, origin=768, load=256).items()}
PROBES, RATE, BATCH = 32, 10000, 128
DEADLINE_S = 240


def budget(mode, count, scaled):
    active = count if mode in ("h1_active", "h2_streams") else 0
    tcp = math.ceil(count / PER_H2_SOCKET) if mode == "h2_streams" else count
    slots = STEPS[-1] + PROBES if scaled else 2048
    # Isolate the global request semaphore once the original upstream limit is tested.
    upstream = slots if scaled else (2048 + PROBES if active > 1024 else 1024)
    room = dict(connections=slots-tcp, requests=slots-active, upstream=upstream-active)
    # Allow for control sockets, listeners, stdio, and idle upstream connections.
    fds = dict(server=tcp+active+2*PROBES+128, holder=tcp+128, load=PROBES+128,
               origin=active+PROBES+128)
    pairs = tcp + active + 2 * PROBES + 128
    return dict(front_tcp=tcp, held_upstream=active, fd_estimate=fds, port_estimate=pairs,
                min_available_kib=sum(RSS_KIB.values())+64*pairs+512*1024,
                kubio_slots=slots, kubio_max_in_flight=upstream, kubio_headroom=room)


def available_kib():
    memory = Path("/proc/meminfo").read_text().split("MemAvailable:")[1].split()[0]
    available = int(memory)
    for line in Path("/proc/self/cgroup").read_text().splitlines():
        if line.startswith("0::"):
            base = Path("/sys/fs/cgroup")
            group = base / line[3:].lstrip("/")
            while group != base:
                limit = group / "memory.max"
                if limit.exists() and (value := limit.read_text().strip()) != "max":
                    free = int(value) - int((group / "memory.current").read_text())
                    available = min(available, free // 1024)
                group = group.parent
    return available


def preflight(plan, meta, available):
    if max(plan["fd_estimate"].values()) > meta["fd_limit"][0]:
        return "fd limit"
    lo, hi = meta["ephemeral_range"]
    if hi-lo+1 < plan["port_estimate"]:
        return "ephemeral range"
    if meta["somaxconn"] < BATCH:
        return "accept queue"
    if available < plan["min_available_kib"]:
        return "available memory"


def check(**pids):
    for role, pid in pids.items():
        if rss(pid) > RSS_KIB[role]:
            raise MemoryError(f"{role} sampled RSS exceeded {RSS_KIB[role]} KiB")


def control(port, release=False):
    with contextlib.closing(connect(port)) as client:
        client.request("POST" if release else "GET", "/release" if release else "/state")
        response = client.getresponse()
        assert response.status == (204 if release else 200)
        if not release:
            return int(response.read(10))


def wait_held(port, target):
    until = CLOCK() + 4
    while (actual := control(port)) != target:
        if CLOCK() > until:
            raise TimeoutError(f"origin holding {actual} of {target}")
        time.sleep(.01)


def ordinary(port, path="/api"):
    with contextlib.closing(connect(port)) as client:
        get(client, path)
        response = client.getresponse()
        if response.status == 200:
            expected = DATA if path == "/api" else b"ok"
            assert response.version == 11 and response.getheader("Content-Type") == TYPE
            assert response.getheader("Content-Length") == str(len(expected))
            assert response.read(len(expected)+1) == expected
        return response.status


def rejection(port, which):
    try:
        return ordinary(port)
    except (ConnectionResetError, BrokenPipeError, http.client.RemoteDisconnected):
        if which != "connections":
            raise
        return "closed"


def classify(data, seconds, rate=RATE):
    planned = rate * seconds
    bad = data["errors"] + data["missed"]
    assert 0 <= data["timeouts"] <= data["errors"] and data["ok"] + bad == planned
    data["error_rate"] = bad / planned
    return passed(data, planned)


def load(folder, cpus, pids, port, warmup, seconds, rate):
    args = [folder/"load", "-url", f"http://{IP}:{port}/api", "-host", HOST, "-sha256", sha(DATA),
            "-type", TYPE, "-max-bytes", str(len(DATA)), "-rate", str(rate),
            "-concurrency", str(PROBES), "-warmup", f"{warmup}s",
            "-duration", f"{seconds}s", "-pid", str(pids["server"]), "-max-rss-kib", str(RSS_KIB["server"]),
            "-max-client-rss-kib", str(RSS_KIB["load"])]
    start_cpu = cpu(pids["origin"])
    deadline = CLOCK() + warmup + seconds + 10
    with process(args, folder, cpus) as proc:
        while True:
            try:
                output, _ = proc.communicate(timeout=.1)
                break
            except subprocess.TimeoutExpired:
                if CLOCK() >= deadline:
                    raise TimeoutError("API probe deadline")
                if proc.poll() is None:
                    try:
                        check(**pids, load=proc.pid)
                    except FileNotFoundError:
                        if proc.poll() is None:
                            raise
        if proc.returncode:
            raise RuntimeError(f"API probes exited {proc.returncode}")
    data = json.loads(output)
    data["origin_cpu_incl_warmup_s"] = round(cpu(pids["origin"]) - start_cpu, 3)
    return data


def snapshot(pids, front, upstream):
    check(**pids)
    clients, incoming = socket_info(front)
    targets, outgoing = socket_info(upstream, "dport")
    return dict(front_tcp=clients, upstream_tcp=targets, front_skmem_bytes=incoming,
                upstream_skmem_bytes=outgoing, held=control(upstream),
                rss_kib={k: rss(v) for k, v in pids.items()},
                fds={k: len(os.listdir(f"/proc/{v}/fd")) for k, v in pids.items()})


def trial(folder, bins, meta, row, server, origin, cfg, http_port, https, upstream):
    plan, mode, count = row["budget"], row["mode"], row["count"]
    active = plan["held_upstream"] > 0
    multiplex = mode == "h2_streams"
    tls = multiplex or mode == "tls_idle"
    front = https if tls else http_port
    protocol = "h2" if multiplex else "http/1.1"
    ctx = context(folder, protocol) if tls else None
    pids = dict(server=server.pid, holder=os.getpid(), origin=origin.pid)
    until = CLOCK() + 4
    while True:
        if server.poll() is not None:
            raise RuntimeError((folder / "server.log").read_text()[-500:])
        try:
            assert ordinary(http_port) == 200
            break
        except ConnectionRefusedError:
            if CLOCK() > until:
                raise
            time.sleep(.005)
    row["idle"] = snapshot(pids, front, upstream)
    assert row["idle"]["front_tcp"] == 0
    clients, streams = [], []
    start = CLOCK()
    with contextlib.ExitStack() as stack:
        opened = 0
        while opened < count:
            if opened % 32 == 0:
                check(**pids)
            client = connect(front, ctx, protocol)
            stack.callback(client.close)
            clients.append(client)
            if multiplex:
                size = min(PER_H2_SOCKET, count-opened)
                streams.append(Multiplex(client.sock, size))
                opened += size
            else:
                if active:
                    get(client, "/hold")
                else:
                    probe(client)
                opened += 1
            if active and (opened % BATCH == 0 or opened == count):
                wait_held(upstream, opened)

        row["setup_s"] = round(CLOCK()-start, 4)
        row["before"] = before = snapshot(pids, front, upstream)
        assert before["front_tcp"] == plan["front_tcp"] == len(clients)
        assert before["held"] == plan["held_upstream"] <= before["upstream_tcp"]
        delta = before["rss_kib"]["server"] - row["idle"]["rss_kib"]["server"]
        row["additional_kib_per_unit"] = round(delta/count, 3)
        if row["server"] == "kubio":
            status = json.loads(subprocess.check_output([bins["kubio"], "status", "-c", cfg], timeout=3))
            row["kubio_active"] = [status["connections"], status["active_requests"]]
            assert row["kubio_active"] == [len(clients), plan["held_upstream"]]
        boundary = next((key for key, room in plan["kubio_headroom"].items() if room == 0), None)
        if boundary:
            row["expected_limit"] = boundary
            row["extra_api"] = [rejection(http_port, boundary) for _ in range(3)]
            assert row["extra_api"] == ["closed" if boundary == "connections" else 503] * 3
            if boundary != "connections":
                row["extra_local"] = ordinary(http_port, "/probe")
                assert row["extra_local"] == (200 if boundary == "upstream" else 503)
        else:
            row["probe"] = load(folder, meta["affinity"][2:5], pids, http_port,
                                meta["warmup_s"], meta["seconds"], meta["rate"])
            row["slo"] = classify(row["probe"], meta["seconds"], meta["rate"])
        time.sleep(.08)
        row["after"] = after = snapshot(pids, front, upstream)
        assert after["front_tcp"] == len(clients) and after["held"] == plan["held_upstream"]
        if active:
            control(upstream, release=True)
        if multiplex:
            for stream in streams:
                stream.finish()
        else:
            for i, client in enumerate(clients):
                if i % BATCH == 0:
                    check(**pids)
                if active:
                    verify(client)
                else:
                    probe(client)
        row["verified"] = count
        row["oldest_lifetime_s"] = round(CLOCK()-start, 4)

    # Explicitly check recovery on the same server, including a new 1 KiB proxy request.
    released = CLOCK()
    wait_held(upstream, 0)
    time.sleep(.25)
    row["released"] = snapshot(pids, front, upstream)
    while row["released"]["front_tcp"] and CLOCK()-released < 3:
        time.sleep(.1)
        row["released"] = snapshot(pids, front, upstream)
    row["release_observation_s"] = round(CLOCK()-released, 4)
    assert row["released"]["front_tcp"] == 0 and row["released"]["upstream_tcp"] <= PROBES+1
    row["reconnect_api"] = [ordinary(http_port) for _ in range(3)]
    assert row["reconnect_api"] == [200]*3
    if tls:
        with contextlib.closing(connect(https, ctx, protocol)) as client:
            if multiplex:
                Multiplex(client.sock, 1).finish()
            else:
                probe(client)
        row["reconnect_alpn"] = protocol
    row["status"] = "limit_verified" if boundary else ("pass" if row["slo"] else "slo_failed")


def sample(folder, bins, meta, row):
    cpus, plan, name = meta["affinity"], row["budget"], row["server"]
    with process([folder/"origin"], folder, cpus[5:]) as origin:
        if not select.select([origin.stdout], [], [], 4)[0]:
            raise TimeoutError("origin startup")
        address, port = origin.stdout.readline().decode().strip().split(":")
        assert address == IP
        upstream = int(port)
        http_port, https = ports(2)
        filename, text = config(name, http_port, https, upstream, capacity=True,
                                slots=plan["kubio_slots"] if meta["scaled"] else None,
                                max_in_flight=plan["kubio_max_in_flight"])
        cfg = folder / filename
        cfg.write_text(text)
        args = [bins[name], "run", "--config" if name == "caddy" else "-c", cfg]
        with process(args, folder, cpus[:2]) as server:
            trial(folder, bins, meta, row, server, origin, cfg, http_port, https, upstream)


def matrix(meta):
    for mode, counts in meta["stages"].items():
        for count in counts:
            for repeat in range(meta["repeats"]):
                names = list(LEGACY) if meta["scaled"] else ["kubio"]
                for name in names[::(-1)**repeat]:
                    yield (mode, count, repeat, name)


def keys(rows):
    return [(r["mode"], r["count"], r["repeat"], r["server"]) for r in rows]


def audit(result):
    """Check every completed entry, including when resuming a partial run."""
    if not __debug__:
        raise ValueError("capacity checks require assertions")
    rows, meta = result["rows"], result["meta"]
    jobs = list(matrix(meta))
    if keys(rows) != jobs[:len(rows)]:
        raise ValueError("capacity checkpoint mismatch")
    for row in rows:
        count = row["count"]
        plan = budget(row["mode"], count, meta["scaled"])
        assert row["budget"] == plan and row["certificate_sha256"] == meta["certificate_sha256"]
        if row["status"] == "skipped":
            assert row["reason"] == preflight(plan, meta, row["available_kib"])
            continue
        for point in ("before", "after"):
            assert row[point]["front_tcp"] == plan["front_tcp"]
            assert row[point]["held"] == plan["held_upstream"]
        if row["server"] == "kubio":
            assert row["kubio_active"] == [plan["front_tcp"], plan["held_upstream"]]
        assert row["verified"] == count and row["reconnect_api"] == [200]*3
        assert row["released"]["front_tcp"] == row["released"]["held"] == 0
        if row["mode"] in ("tls_idle", "h2_streams"):
            assert row["reconnect_alpn"] == ("h2" if row["mode"] == "h2_streams" else "http/1.1")
        if 0 in plan["kubio_headroom"].values():
            which = row["expected_limit"]
            assert plan["kubio_headroom"][which] == 0 and row["status"] == "limit_verified"
            assert row["extra_api"] == ["closed" if which == "connections" else 503]*3
            if which != "connections":
                assert row["extra_local"] == (200 if which == "upstream" else 503)
        else:
            sample = dict(row["probe"])
            assert sample["seconds"] >= meta["seconds"]
            assert not sample["ok"] or sample["protocol"] == "HTTP/1.1"
            assert row["slo"] == classify(sample, meta["seconds"], meta["rate"]) and row["probe"] == sample
            assert row["status"] == ("pass" if row["slo"] else "slo_failed")
    return len(rows) == len(jobs) and all(r["status"] != "skipped" for r in rows)


def deadline(*_):
    raise TimeoutError("stage deadline")


def run(folder, bins, meta, output, resume):
    result = restore(output, dict(meta=meta), resume)
    jobs = list(matrix(meta))
    if resume and audit(result) != result["complete"]:
        raise ValueError("incorrect completion flag")
    if result.get("complete"):
        return
    for source, target in [("load.go", "load"), ("capacity_origin.go", "origin")]:
        subprocess.run(["go", "build", "-o", folder/target, HERE/source], timeout=120, check=True)
    signal.signal(signal.SIGALRM, deadline)
    rows = result["rows"]
    for index, (mode, count, repeat, name) in enumerate(jobs):
        if index < len(rows) and rows[index]["status"] != "skipped":
            continue
        plan = budget(mode, count, meta["scaled"])
        row = dict(mode=mode, count=count, repeat=repeat, server=name, budget=plan, started_utc=stamp(),
                   available_kib=available_kib(), certificate_sha256=sha((folder/"leaf.pem").read_bytes()))
        reason = preflight(plan, meta, row["available_kib"])
        if reason:
            row.update(status="skipped", reason=reason)
        else:
            signal.alarm(DEADLINE_S)
            try:
                sample(folder, bins, meta, row)
            except (AssertionError, MemoryError, OSError, RuntimeError, ValueError,
                    http.client.HTTPException, h2.exceptions.H2Error, subprocess.SubprocessError) as exc:
                error = traceback.extract_tb(exc.__traceback__)[-1]
                row.update(status="aborted", reason=repr(exc), function=error.name, line=error.lineno)
            finally:
                signal.alarm(0)
        row["finished_utc"] = stamp()
        if row["status"] == "aborted":
            result.setdefault("aborted_attempts", []).append(row)
        elif index < len(rows):
            result.setdefault("previous_skips", []).append(rows[index])
            rows[index] = row
        else:
            rows.append(row)
        result["complete"] = len(rows) == len(jobs) and all(r["status"] != "skipped" for r in rows)
        checkpoint(output, result)
        print(mode, count, repeat, name, row["status"], row.get("reason", ""),
              row.get("probe", {}).get("p99_ms"), flush=True)
        if row["status"] == "aborted":
            raise RuntimeError("stage stopped; inspect checkpoint before resuming")


def main(options, parser):
    if not __debug__ or platform.system() != "Linux":
        parser.error("Linux and assertion checks required")
    if not os.environ.get("KUBIO_WORK"):
        parser.error("source scripts/env.sh first")
    rate = RATE if options.probe_rate is None else options.probe_rate
    if not 1 <= rate <= 20000:
        parser.error("expected 1..20000 normal API requests/s")
    scaled = options.capacity == "scaled"
    if options.lean or options.handshake_p256 or options.steps and not scaled:
        parser.error("capacity uses standard builds and TLS settings; --steps is for scaled trials")
    steps = options.steps or STEPS
    modes = options.modes or list(BOUNDARY)
    if steps != sorted(set(steps)) or steps[0] < 1 or steps[-1] > 10000 or len(steps) > 16:
        parser.error("expected at most 16 increasing counts in 1..10000")
    if len(set(modes)) != len(modes):
        parser.error("repeated mode")
    if options.output.exists() != options.resume:
        parser.error("new file required unless resuming an existing file")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = options.fd_limit if options.fd_limit is not None else min(hard, 32768)
    if target < 256 or target > min(32768, hard):
        parser.error("process soft FD limit must be in 256..min(32768, hard limit)")
    # Go can raise the soft limit at startup. Bind both for this CLI and its children.
    resource.setrlimit(resource.RLIMIT_NOFILE, (target, target))
    cpus = sorted(os.sched_getaffinity(0))[:6]
    if len(cpus) < 6:
        parser.error("six logical CPUs required")
    os.sched_setaffinity(0, cpus[2:5])
    bins = {k: Path(os.environ[k.upper()]).resolve() for k in LEGACY}
    meta = environment(bins, cpus, [HERE/f for f in ("connections.py", "capacity.py", "load.go",
                             "capacity_origin.go", "run.py", "experiment.py", "../tests/tls.py")])
    if meta["executable"]["caddy"]["sha256"] != EXE_SHA:
        parser.error("official Caddy v2.11.9 linux amd64 required")
    meta.update(h2=h2.__version__, original_fd_limit=[soft, hard], rss_kib=RSS_KIB,
                somaxconn=int(Path("/proc/sys/net/core/somaxconn").read_text()),
                ephemeral_range=list(map(int, Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split())),
                api_sha256=sha(DATA), concurrency=PROBES, rate=rate, streams_per_socket=PER_H2_SOCKET,
                deadline_s=DEADLINE_S, batch=BATCH, scaled=scaled,
                stages={k: steps if scaled else BOUNDARY[k] for k in modes},
                warmup_s=15 if options.formal else .5, seconds=60 if options.formal else 3,
                repeats=5 if options.formal else 2)
    os.environ.pop("SSLKEYLOGFILE", None)
    with exclusive(), tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as tmp:
        certs = (Path(os.environ["KUBIO_WORK"]) / "capacity-certs").resolve()
        if not certs.is_relative_to(Path(os.environ["TMPDIR"]).resolve()):
            parser.error("source scripts/env.sh to use a private KUBIO_WORK below TMPDIR")
        if not certs.exists():
            certs.mkdir(mode=0o700)
            openssl(certs)
        folder = Path(tmp)
        for name in ("ca.pem", "leaf.pem", "leaf.key"):
            (folder/name).symlink_to(certs/name)
        meta["certificate_sha256"] = sha((certs/"leaf.pem").read_bytes())
        run(folder, bins, meta, options.output, options.resume)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verify a capacity result and list all stages.")
    parser.add_argument("file", type=Path)
    data = json.loads(parser.parse_args().file.read_text())
    if not audit(data) or not data["complete"]:
        parser.error("incomplete capacity measurement")
    print("mode count repeat server status tcp peak_RSS_KiB peak_FD KiB/unit p99_ms failed+missed")
    for item in data["rows"]:
        api = item.get("probe", {})
        print(*keys([item])[0], item["status"], item["before"]["front_tcp"],
              api.get("peak_rss_kib", "-"), api.get("fds", "-"), item["additional_kib_per_unit"],
              api.get("p99_ms", "-"), api["errors"] + api["missed"] if api else "-")
