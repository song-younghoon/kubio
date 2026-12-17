"""Offline audit and loopback-only service diagnostics, with no scheduled requests."""

import argparse
import contextlib
import http.server
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from m11_cpu import topology
from m36_life_check import (
    AXES,
    CAP,
    CYCLES,
    IDLE,
    SIZES,
    cycle_config,
    document,
    markdown,
    verify,
)
from m36_memory import snapshot

HERE = Path(__file__).resolve().parent
saved = sys.path[:]
sys.path.insert(0, str(HERE.parent / "examples/m35"))
import demo

sys.path[:] = saved

IP = demo.IP
HOST = demo.HOST
GAUGES = (
    "generation",
    "retired_generations",
    "active_requests",
    "active_sse",
    "upstream_in_use",
    "upstream_waiting",
    "runtime_tasks",
    "pools",
    "connections",
    "requests_total",
    "completed_total",
    "cancelled_total",
    "retired_aborted_total",
    "reload_success_total",
    "reload_failure_total",
    "auth_jobs_active",
)


def wait(fn, seconds=1.5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := fn():
            return result
        time.sleep(0.004)
    raise TimeoutError("no matching service state")


def control(path, command):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(2)
        fd = os.open(path.parent / ".kubio", os.O_DIRECTORY)
        try:
            s.connect(f"/proc/self/fd/{fd}/{path.name}.sock")
        finally:
            os.close(fd)
        s.sendall(command.encode() + b"\n")
        with s.makefile("rb") as f:
            if f.readline() != b"OK\n":
                raise RuntimeError(f"rejected {command}")
            return f.read()


def status(path):
    return json.loads(control(path, "status"))


@contextlib.contextmanager
def running(binary, cfg, proof, cpus, lab=None):
    unit = "kubio-m36-" + uuid.uuid4().hex
    cmd = [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--expand-environment=no",
        "--unit=" + unit,
        "--property=MemoryAccounting=yes",
        "taskset",
        "-c",
        ",".join(map(str, cpus)),
        str(binary),
        "run",
        "-c",
        str(cfg),
    ]
    with (
        tempfile.TemporaryFile() as f,
        subprocess.Popen(
            cmd,
            env=dict(os.environ, TOKIO_WORKER_THREADS=str(len(cpus))),
            stdout=subprocess.DEVNULL,
            stderr=f,
        ) as p,
    ):
        proc = Path("/proc") / str(p.pid)
        try:
            yield p, proc
            assert p.wait(timeout=3) == 0
            assert (
                not proc.exists()
                and not (cfg.parent / ".kubio" / (cfg.name + ".sock")).exists()
            )
            proof["stopped"] = True
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
            f.seek(0)
            log = f.read()
            proof["hits"] = (lab.secret_hits(log) if lab else 0) + int(
                b"-----BEGIN " in log
            )


def inspect_process(p, proc, binary, cpus, proof):
    assert p.poll() is None and (proc / "exe").samefile(binary)
    actual_cpus = sorted(os.sched_getaffinity(p.pid))
    assert actual_cpus == sorted(cpus)
    cg = (proc / "cgroup").read_text()
    assert "kubio-m36-" in cg and cg != (Path("/proc/self/cgroup")).read_text()
    proof.update(cpus=cpus, live=demo.sha((proc / "exe").read_bytes()), dedicated=True)


class Trial(demo.Trial):
    def sample(self, name, quiet=False):
        result = super().sample(name, quiet)
        if result:
            row = snapshot(int(self.proc.name), name)
            self.data["points"][name] = row
        return result

    @contextlib.contextmanager
    def scoped(self, cpus):
        self.call("check")
        with running(self.kubio, self.cfg, self.data, cpus, self.lab) as (p, proc):
            self.proc = proc
            wait(lambda: self.sample("start"), 3)
            inspect_process(p, proc, self.kubio, cpus, self.data)
            yield
            wait(lambda: self.sample("quiet", quiet=True), 3)
            self.call("stop")
            self.data["exit"] = p.wait(timeout=3)
            wait(lambda: not any(self.lab.connections().values()))
            self.data["cleanup"] = {
                "upstream": self.lab.connections(),
                "process_gone": not proc.exists(),
                "socket_gone": not (self.root / ".kubio/shop.toml.sock").exists(),
            }


def service(row, binary, cpus):
    row.update(mixed=False, points={})
    with tempfile.TemporaryDirectory() as tmp, demo.Shop() as lab:
        trial = Trial(binary, Path(tmp), lab, row)
        with trial.scoped(cpus), contextlib.ExitStack() as stack:
            trial.stages(stack, False, None)
    row["secret_hits"] += lab.secret_hits(json.dumps(row).encode()) + row["hits"]
    demo.replay.check(row)


def business(trial, secure, auth):
    """Use only the authorized identity flow or a clean request with no credentials."""
    trial.lab.intents[1] = "get"
    headers, _ = trial.lab.issue(1)
    before = time.monotonic_ns()
    if secure:
        conn = trial.connect("probe")
    else:
        conn = socket.create_connection((IP, trial.sockets["HTTP"]), timeout=2)
    with conn:
        start = time.monotonic_ns()
        fields = headers.items() if auth else [("X-Order", "1")]
        with demo.request(conn, demo.PATH, fields, host=HOST) as r:
            assert r.status == 200 and r.read() == b"A" and r.getheader("X-Peer") == "A"
            end = time.monotonic_ns()
            trial.data.update(connect_ns=start - before, request_ns=end - start)


def publish(trial, record, alarm):
    """Observe 256 distinct publications in both processes, alternating two leaves."""
    ca, key = demo.fixture.issue("Control", int(time.time()) + 90 * 86400)
    leaf, k = demo.fixture.issue(
        HOST, int(time.time()) + (1 if alarm else 30) * 86400, ca, key
    )
    with trial.trust.open("ab") as f:
        f.write(ca.public_bytes(demo.pem.Encoding.PEM))
    trial.leaves["new"] = (
        leaf.public_bytes(demo.pem.Encoding.PEM),
        k.private_bytes(
            demo.pem.Encoding.PEM,
            demo.pem.PrivateFormat.PKCS8,
            demo.pem.NoEncryption(),
        ),
    )
    record["leaves"]["new"].update(
        begin=int(leaf.not_valid_before_utc.timestamp()),
        end=int(leaf.not_valid_after_utc.timestamp()),
        fingerprint=demo.sha(leaf.public_bytes(demo.pem.Encoding.DER)),
    )
    init = json.loads(control(trial.cfg, "cert events"))
    record["before_events"] = init["latest"]
    record["changes"] = []
    for n in range(256):
        trial.install("old" if n % 2 else "new")
        report = json.loads(control(trial.cfg, "cert reload"))
        record["changes"].append([report["generation"], report["changed"]])


def features(row, binary, cpus, variant):
    with tempfile.TemporaryDirectory() as tmp, demo.Shop() as lab:
        trial = demo.Trial(binary, Path(tmp), lab, row)
        doc = document(variant, trial.sockets)
        trial.cfg.write_text(doc)
        row.update(config=demo.sha(doc.encode()), points={})
        with running(binary, trial.cfg, row, cpus, lab) as (p, proc):
            # The first completed active probes prove startup without querying status.
            wait(lambda: {q["target"] for q in lab.data["probes"]} == {"A", "B"}, 3)
            inspect_process(p, proc, binary, cpus, row)

            def mark(label):
                row["points"][label] = snapshot(p.pid, label)

            mark("ready")
            business(trial, variant != "http", variant not in ("http", "tls"))
            time.sleep(0.025)
            mark("served")
            row["queries"] = []
            if variant == "status":
                for _ in range(8):
                    start = time.monotonic_ns()
                    g = status(trial.cfg)["generation"]
                    row["queries"].append([start, time.monotonic_ns(), g])
            time.sleep(0.025)
            mark("observed")
            st = status(trial.cfg)
            row.update(active={k: st[k] for k in GAUGES}, upstream=lab.connections())
            if variant in ("empty", "history"):
                publish(trial, row, variant == "history")
                time.sleep(0.03)
                mark("published")
                events = json.loads(control(trial.cfg, "cert events"))
                row["history"] = {
                    k: events[k] for k in ("capacity", "latest", "overwritten")
                }
                row["events"] = [
                    [
                        i[k]
                        for k in (
                            "seq",
                            "host",
                            "generation",
                            "version",
                            "trigger",
                            "risk",
                            "previous",
                            "not_after",
                        )
                    ]
                    for i in events["events"]
                ]
                mark("read")
            control(trial.cfg, "stop")
        wait(lambda: not any(lab.connections().values()))
        row["secret_hits"] += lab.secret_hits(json.dumps(row).encode()) + row["hits"]


@contextlib.contextmanager
def peer(row):
    """Count accepted and closed upstream sockets. Send heartbeats until cancellation."""

    class Server(http.server.ThreadingHTTPServer):
        lock = threading.Lock()
        live = 0

        def handle_error(self, *_):
            row["errors"] += 1

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, *_):
            pass

        def track(self, delta):
            with self.server.lock:
                self.server.live += delta
                row["io"].append([time.monotonic_ns(), delta])

        def setup(self):
            super().setup()
            self.track(1)

        def finish(self):
            try:
                super().finish()
            finally:
                self.track(-1)

        def do_GET(self):
            item = [time.monotonic_ns(), self.path, self.headers["X-Generation"]]
            row["received"].append(item)
            self.send_response(200)
            if self.path.startswith("/events/"):
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                try:
                    self.wfile.write(b"data: start\n\n")
                    self.connection.settimeout(2)
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        time.sleep(0.008)
                        self.wfile.write(b": waiting\n\n")
                    raise TimeoutError("SSE upstream not cancelled")
                except (BrokenPipeError, ConnectionResetError):
                    item.append(time.monotonic_ns())
            else:
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

    with Server((IP, 0), Handler) as srv:
        thread = threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield srv
        finally:
            srv.shutdown()
            thread.join()


def cycles(row, binary, cpus):
    row.update(points={}, io=[], received=[], errors=0, delivered=[], revisions=[])
    with tempfile.TemporaryDirectory() as tmp, peer(row) as origin:
        cfg = Path(tmp) / "cycles.toml"
        port = demo.ports(1)[0]
        row.update(http=port, origin=origin.server_port)

        def prepare(g):
            cfg.write_text(cycle_config(port, origin.server_port, g))
            row["revisions"].append(demo.sha(cfg.read_bytes()))

        def connect():
            return socket.create_connection((IP, port), timeout=2)

        def ordinary(n):
            with connect() as s, demo.request(s, f"/once/{n}", [], host=HOST) as r:
                assert r.status == 200 and r.read() == b"ok"
                row["delivered"].append(r.getheader("X-Generation"))

        prepare(1)
        with running(binary, cfg, row, cpus) as (p, proc):

            def ready():
                try:
                    return status(cfg)["ready"]
                except OSError:
                    return False

            wait(ready, 3)
            inspect_process(p, proc, binary, cpus, row)

            def mark(name, hold=False):
                def settled():
                    st = status(cfg)
                    return (
                        st
                        if (hold or not (origin.live or any(st[k] for k in IDLE)))
                        else None
                    )

                state = wait(settled)
                row["points"][name] = {
                    "memory": snapshot(p.pid, name),
                    "state": {k: state[k] for k in GAUGES},
                    "peers": origin.live,
                }

            ordinary(0)
            mark("warm")
            for n in range(1, CYCLES + 1):
                with (
                    connect() as s,
                    demo.request(s, f"/events/{n}", [], host=HOST) as r,
                ):
                    assert r.status == 200 and r.read(13) == b"data: start\n\n"
                    row["delivered"].append(r.getheader("X-Generation"))
                    prepare(n + 1)
                    assert control(cfg, "reload").strip() == b"reloaded"
                    if n in SIZES:
                        mark(f"held{n}", hold=True)
                    ordinary(n)
                mark(f"quiet{n}")
            time.sleep(0.2)
            mark("end")
            control(cfg, "stop")


def main():
    from m36_life_check import plan

    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("out", type=Path)
    args.add_argument("--dry-run", action="store_true")
    args.add_argument("--audit", action="store_true")
    opt = args.parse_args()
    if not __debug__:
        args.error("assertions required")
    out = opt.out
    if opt.audit:
        print(markdown(verify(out)))
        return
    root = Path(os.environ["KUBIO_WORK"])
    binaries = {x: root / x / "target/release/kubio" for x in "KB"}
    contract = plan(
        topology()["product"],
        {k: demo.sha(v.read_bytes()) for k, v in binaries.items()},
    )
    seal = out.with_suffix(".plan.json")
    if opt.dry_run:
        demo.write(seal, contract)
        print(CAP, "s cap for", contract["order"])
        return
    assert not out.exists() and json.loads(seal.read_bytes()) == contract
    start = time.monotonic()
    data = {"rows": {}, "plan_sha256": demo.sha(seal.read_bytes())}

    def stop(*_):
        raise TimeoutError("service cap")

    signal.signal(signal.SIGALRM, stop)
    signal.alarm(CAP - 3)
    try:
        for tag in contract["order"]:
            print(tag, flush=True)
            arm, variant = tag.split("/")
            row = data["rows"][tag] = {}
            before = time.monotonic()
            binary = binaries[arm]
            if variant in AXES:
                features(row, binary, contract["cpus"], variant)
            else:
                {"service": service, "cycles": cycles}[variant](
                    row, binary, contract["cpus"]
                )
            row["elapsed"] = time.monotonic() - before
    except BaseException as exc:
        data["failure"] = type(exc).__name__
        raise
    finally:
        signal.alarm(0)
        data["elapsed"] = time.monotonic() - start
        demo.write(out, data)
    print(markdown(verify(out)))


if __name__ == "__main__":
    main()
