"""Finite checkpoints. One process per treatment, no requests during PSS readings."""

import argparse
import http.client
import json
import os
import signal
import socket
import socketserver
import tempfile
import threading
import time
from pathlib import Path

from experiment import digest, checkpoint
from m8_server import process
from m10_resources import _scope
from m11_cpu import topology
from m36_memory import snapshot

HOST = "127.0.0.1"
WORK = Path(os.environ.get("KUBIO_WORK", "."))
BINDIR = "target/release/kubio"


def template(n, r, kind):
    scheme = "https" if kind.startswith("tls") else "http"
    lines = ["[server]", 'http_listen = "127.0.0.1:@FRONT@"']
    for i in range(n):
        lines.extend(
            (f"[upstream.u{i:02}]", f'targets = ["{scheme}://127.0.0.1:@ORIGIN@"]')
        )
        if kind == "tls_ca":
            lines.append('ca_file = "ca.pem"')
    lines.extend(("[[site]]", 'host = "s.test"', 'tls = "off"'))
    for i in range(r):
        lines.extend(("[[site.route]]", f'path = "/p{i:02}"'))
        lines.append(
            f'upstream = "u{i % n:02}"' if n else 'respond = {status=200, body="ok"}'
        )
    return "\n".join(lines) + "\n"


def plan(score):
    jobs = []

    def add(arm, n, r, kind="pool", block=0):
        jobs.append(
            {
                "arm": arm,
                "pools": n,
                "routes": r,
                "kind": kind,
                "block": block,
                "input": template(n, r, kind),
            }
        )

    if score:
        for n in [1, 16, 64]:
            for i, seq in enumerate(("KK", "KB", "BK", "BK", "KB")):
                for arm in seq:
                    add(arm, n, n, block=i)
    else:
        for n in (0, 1):
            for a in "XKKX":
                add(a, n, 1, "base")
        for n in (32, 128):
            add("K", 1, 1, "connections" + str(n))
        for r in (16, 64):
            for n in (1, r):
                add("K", n, r)
        add("X", 64, 64)
        for kind in ("tls", "tls_ca"):
            add("K", 1, 64, kind)
            add("K", 64, 64, kind)
    return {
        "cpu": topology()["product"],
        "jobs": jobs,
        "maps": not score,
        "cap": 24 if score else 30,
        "estimate": len(jobs) * 0.48 + 3,
        "versions": {a: digest(WORK / a / BINDIR) for a in ("KB" if score else "XK")},
        "inputs": {
            p: digest(Path(__file__).with_name(p))
            for p in ("m36_diag.py", "m36_memory.py")
        },
        "settle_ms": 40,
        "gap_ms": 20,
        "replicates": 3,
        "metric": "median of three rollups starting 40 ms after last verified response with one open H1 client and one idle TCP per pool, no control query yet",
        "threshold": {
            "pools": 64,
            "median_kib": 1024,
            "median_pct": 5,
            "min_wins": 3,
            "repeat": "strictly above absolute KK percent",
        },
    }


def wait(check):
    end = time.monotonic() + 1.4
    while not check():
        if time.monotonic() >= end:
            raise TimeoutError("checkpoint not reached")
        time.sleep(0.002)


class Origin(socketserver.ThreadingTCPServer):
    request_queue_size = 256
    daemon_threads = True

    def __init__(self):
        self.guard = threading.Lock()
        self.release = threading.Event()
        self.release.set()
        self.alive = set()
        self.calls = []
        super().__init__((HOST, 0), Handler)

    def state(self):
        with self.guard:
            return len(self.alive), len(self.calls)


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        o = self.server
        with o.guard:
            o.alive.add(self.client_address)
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            while line := self.rfile.readline():
                method, path, _ = line.decode().split()
                assert method == "GET"
                while self.rfile.readline() not in (b"", b"\r\n"):
                    pass
                with o.guard:
                    o.calls.append([path, self.client_address[1]])
                if not o.release.wait(3):
                    return
                body = path.encode()
                self.wfile.write(
                    b"HTTP/1.1 200 OK\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\n\r\n"
                    + body
                )
        except (ConnectionError, TimeoutError):
            pass
        finally:
            with o.guard:
                o.alive.remove(self.client_address)


def status(folder):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(1)
        s.connect(str(folder / ".kubio/site.toml.sock"))
        s.sendall(b"status\n")
        with s.makefile("rb") as f:
            assert f.readline() == b"OK\n"
            data = json.loads(f.read())
    return {
        k: data[k]
        for k in (
            "ready",
            "upstream_in_use",
            "active_requests",
            "upstream_waiting",
            "connections",
            "retired_generations",
            "pools",
            "runtime_tasks",
            "generation",
        )
    }


def competing(binary):
    stat = binary.stat()
    count = 0
    for path in Path("/proc").glob("[0-9]*/exe"):
        try:
            if os.path.samestat(stat, path.stat()):
                count += 1
        except OSError:
            pass
    return count


def response(conn, path):
    r = conn.getresponse()
    assert (r.status, r.read()) == (200, path.encode())


def trial(j, plan, o, folder):
    n, r, kind = j["pools"], j["routes"], j["kind"]
    binary = WORK / j["arm"] / BINDIR
    assert competing(binary) == 0
    with socket.socket() as temp:
        temp.bind((HOST, 0))
        front = temp.getsockname()[1]
    text = (
        j["input"]
        .replace("@ORIGIN@", str(o.server_address[1]))
        .replace("@FRONT@", str(front))
    )
    (folder / "site.toml").write_text(text)
    if kind == "tls_ca":
        (folder / "ca.pem").write_bytes((WORK / "m8-certs/ca.pem").read_bytes())
    begin = time.monotonic_ns()
    res = {
        "front": front,
        "origin": o.server_address[1],
        "config": digest(folder / "site.toml"),
        "begin": begin,
        "points": [],
        "job": {k: v for k, v in j.items() if k != "input"},
    }
    peers = []

    def connect():
        c = http.client.HTTPConnection(HOST, front, timeout=2)
        c.connect()
        peers.append(c)
        return c

    with process([binary, "run", "-c", "site.toml"], folder, plan["cpu"], True) as p:

        def listening():
            assert p.poll() is None
            # Passive observation, no readiness request or TLS session.
            if not (folder / ".kubio/site.toml.sock").exists():
                return False
            needle = f"0100007F:{front:04X}"
            with open("/proc/net/tcp") as stream:
                return any(
                    line.split()[1] == needle and line.split()[3] == "0A"
                    for line in stream
                )

        wait(listening)
        res["listen"] = time.monotonic_ns()
        assert Path(f"/proc/{p.pid}/exe").samefile(binary)
        assert _scope(p.pid).joinpath("cgroup.procs").read_text().split() == [
            str(p.pid)
        ]

        def sample(label, reps=1):
            point = {"name": label, "t0": time.monotonic_ns(), "rows": []}
            for idx in range(reps):
                time.sleep((plan["gap_ms"] if idx else plan["settle_ms"]) / 1000)
                snap = snapshot(p.pid, label, maps=plan["maps"] and idx == 0)
                point["rows"].append(snap)
            point.update(origins=o.state()[0], calls=o.state()[1], clients=len(peers))
            res["points"].append(point)
            return point

        def hit(c, i):
            path = f"/p{i:02}"
            c.request("GET", path, headers={"Host": "s.test"})
            response(c, path if n else "ok")

        try:
            sample("ready")
            if kind.startswith("connections"):
                count = int(kind.removeprefix("connections"))
                for _ in range(count):
                    connect()
                wait(lambda: status(folder)["connections"] == count)
                sample("idle")["status"] = status(folder)
                o.release.clear()
                for c in peers:
                    c.request("GET", "/p00", headers={"Host": "s.test"})
                wait(lambda: o.state() == (count, count))
                sample("active")["status"] = status(folder)
                o.release.set()
                for c in peers:
                    response(c, "/p00")
                wait(lambda: o.state()[0] == min(16, count))
                sample("returned")["status"] = status(folder)
            elif not kind.startswith("tls"):
                res["start_first"] = time.monotonic_ns()
                client = connect()
                hit(client, 0)
                res["first"] = time.monotonic_ns()
                sample("first")
                for i in range(1, r if kind == "pool" else 17):
                    hit(client, i if kind == "pool" else 0)
                sample("used", 3)
                if kind == "pool":
                    res["state"] = status(folder)
                    sample("queried")
            res["same_image"] = competing(binary)
        finally:
            o.release.set()
            for c in peers:
                c.close()
    wait(lambda: o.state()[0] == 0)
    res.update(receipts=o.calls, closed=True)
    o.calls = []
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("output", type=Path)
    ap.add_argument("--score", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not __debug__:
        ap.error("assertions required")
    path = args.output
    seal = path.with_suffix(".plan.json")
    spec = plan(args.score)
    assert not path.exists()
    if args.dry_run:
        assert not seal.exists()
        checkpoint(seal, spec)
        print(len(spec["jobs"]), spec["estimate"], spec["cap"])
        return
    assert json.loads(seal.read_bytes()) == spec

    def stop(*_):
        raise TimeoutError("phase deadline")

    signal.signal(signal.SIGALRM, stop)
    signal.alarm(spec["cap"])
    data = {"plan": digest(seal), "rows": []}
    try:
        with Origin() as origin:
            thread = threading.Thread(
                target=origin.serve_forever, args=(0.01,), daemon=True
            )
            thread.start()
            try:
                for job in spec["jobs"]:
                    with tempfile.TemporaryDirectory(dir=WORK) as t:
                        row = trial(job, spec, origin, Path(t))
                    data["rows"].append(row)
                    checkpoint(path, data)
                    print(
                        job["arm"],
                        job["kind"],
                        job["pools"],
                        [s["rows"][0]["pss"] for s in row["points"]],
                        flush=True,
                    )
            finally:
                origin.shutdown()
                thread.join(timeout=1)
    except BaseException as error:
        data["error"] = type(error).__name__
        checkpoint(path, data)
        raise
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    main()
