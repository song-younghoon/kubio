"""One Kubio PID, two independently failed origins and a continuously checked control service."""

import argparse
import contextlib
import hashlib
import http.client
import itertools
import json
import os
import select
import signal
import socket
import subprocess
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path
from statistics import median

from m21_timeline import render

import tls

IP = "127.0.0.1"
HOST = "manual.test"
MARKER = "not-for-logs-m21"
INTERVAL_MS, CONNECT_MS, HEADER_MS, BUDGET_MS = 100, 150, 300, 500
GRACE_S = 2
PACING_MS = 5
HEALTH_BOUND_MS = 2 * (HEADER_MS + INTERVAL_MS) + 200
NORMAL = 20
ORIGINS = ("O1", "O2", "O3")
STEPS = (
    "healthy",
    "O1-down",
    "reload-refused",
    "reload-B",
    "O2-down",
    "O1-back",
    "O2-back",
    "rollback-A",
    "drain",
)


def require(condition, what):
    if not condition:
        raise ValueError(what)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def plan():
    work = Path(os.environ["KUBIO_WORK"])
    files = {
        "kubio": Path(os.environ["KUBIO"]).resolve(),
        "origin": Path(os.environ.get("M21_ORIGIN", work / "m21-origin-target/release/rust-origin")).resolve(),
        "runner": Path(__file__).resolve(),
        "timeline": Path(__file__).with_name("m21_timeline.py").resolve(),
        "patch": Path(__file__).with_name("m21_origin.patch").resolve(),
        "tls": Path(tls.__file__).resolve(),
    }
    return {
        "order": list(STEPS),
        "files": {k: {"sha256": digest(v), "path": str(v)} for k, v in files.items()},
        "schedule": {
            "health_ms": INTERVAL_MS,
            "connect_ms": CONNECT_MS,
            "header_ms": HEADER_MS,
            "attempts_max": 2,
            "retry_budget_ms": BUDGET_MS,
            "queue_max": 0,
            "grace_s": GRACE_S,
            "scrape_ms": 10,
            "lane_pause_ms": PACING_MS,
        },
        "checks": {
            "detection_ms": HEALTH_BOUND_MS,
            "reentry_ms": HEALTH_BOUND_MS,
            "request_ms": BUDGET_MS + 200,
            "shutdown_ms": GRACE_S * 1000 + 700,
            "streak": NORMAL,
            "streak_deadline_ms": HEALTH_BOUND_MS + 1000,
            "unexpected_T_failures": 0,
            "marker_leaks": 0,
            "residual_permits": 0,
            "accepted_S_outage": [502, 503, 504],
            "after_exclusion": 503,
        },
        "estimate_s": 8,
        "watchdog_s": 23,
        "clock": "monotonic microseconds after start. Origin at_us from origin launch, seen_us at collector.",
    }


def persist(path, value):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        json.dump(value, tmp, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        tmp.write("\n")
    Path(tmp.name).replace(path)


def config(ports, revision):
    http, https, *targets = ports
    text = f"""[server]
http_listen = "{IP}:{http}"
https_listen = "{IP}:{https}"
access_log = true
[server.limits]
grace_s = {GRACE_S}
log_buffer = 8192
"""
    for name, group in (("s", targets[:2]), ("t", targets[2:])):
        text += f"""
[upstream.{name}]
targets = {json.dumps([f"http://{IP}:{port}" for port in group])}
health_path = "/healthz"
health_interval_ms = {INTERVAL_MS}
connect_timeout_ms = {CONNECT_MS}
header_timeout_ms = {HEADER_MS}
max_queue = 0
retries = 1
retry_budget_ms = {BUDGET_MS}
"""
    text += f"""
[[site]]
host = "{HOST}"
tls = {{ cert = "{revision}/leaf.pem", key = "{revision}/leaf.key" }}
http_exceptions = ["/s", "/t", "/events"]
"""
    for path, name in (("/s", "s"), ("/t", "t"), ("/events", "t")):
        text += f"""
[[site.route]]
path = "{path}"
upstream = "{name}"
request_headers = {{ x-probe-rev = "{revision}" }}
response_headers = {{ x-probe-rev = "{revision}" }}
"""
    return text


def control(file, verb):
    directory = file.parent / ".kubio"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
        try:
            s.connect(f"/proc/self/fd/{fd}/{file.name}.sock")
        finally:
            os.close(fd)
        s.sendall(verb.encode("ascii") + b"\n")
        with s.makefile("rb") as reply:
            answer = reply.read(1024 * 1024)
    require(answer.startswith(b"OK\n") and MARKER.encode() not in answer, f"control {verb}")
    return answer[3:].decode("utf8")


def proc_state(proc):
    path = Path("/proc") / str(proc.pid)
    pss = next(l for l in (path / "smaps_rollup").read_text().splitlines() if l.startswith("Pss:"))
    return {"pss_kib": int(pss.split()[1]), "fd": len(os.listdir(path / "fd"))}


def start_request(conn, seq, path):
    conn.request(
        "GET",
        f"{path}?token={MARKER}",
        headers={
            "Host": HOST,
            "X-Test-Seq": str(seq),
            "Authorization": f"Bearer {MARKER}",
            "Cookie": f"x={MARKER}",
        },
    )
    r = conn.getresponse()
    return r, {
        "request_id": int(r.getheader("x-request-id")),
        "status": r.status,
        "revision": r.getheader("x-probe-rev"),
        "client_port": conn.sock.getsockname()[1],
    }


class Feed:
    """Read actual SSE records. The test asks the Rust origin to end on a specific event."""

    def __init__(self, run, role, revision):
        self.run = run
        self.conn = http.client.HTTPConnection(IP, run.ports[0], timeout=GRACE_S + 1)
        run.cleanup.callback(self.conn.close)
        self.seq = next(run.ids)
        self.value = {"service": "T", "kind": role, "id": self.seq, "start_us": run.now()}
        self.response, headers = start_request(self.conn, self.seq, "/events")
        run.cleanup.callback(self.response.close)
        self.value.update(headers)
        run.d["clients"].append(self.value)
        self.value["headers_us"] = run.now()
        self.value["origin"] = "O3"
        self.value["ticks"] = 0
        self.tag = f"data: O3:{revision}:{self.seq} ".encode()
        require(
            headers["status"] == 200
            and headers["revision"] == revision
            and self.response.getheader("content-type") == "text/event-stream",
            "SSE headers",
        )
        self.tick()

    def tick(self):
        require(
            self.response.readline(200) == self.tag + b"tick\n" and self.response.readline(4) == b"\n",
            "independent SSE interrupted",
        )
        self.value["ticks"] += 1
        self.value["last_tick_us"] = self.run.now()

    def release(self):
        self.value["release_us"] = self.run.now()
        (self.run.base / f"release-{self.seq}").touch()
        rest = self.response.read()
        require(rest.endswith(self.tag + b"end\n\n"), "wrong SSE finish or generation")
        self.value.update(end_us=self.run.now(), terminal="complete")
        self.conn.close()

    def expect_cut(self):
        try:
            self.response.read()
        except (http.client.IncompleteRead, ConnectionResetError, BrokenPipeError):
            self.value.update(end_us=self.run.now(), terminal="forced")
        else:
            raise ValueError("unbounded SSE reached clean EOF")
        self.conn.close()


class Trial:
    def __init__(self, base, data, cleanup, start_ns):
        self.base, self.d, self.cleanup, self.start_ns = base, data, cleanup, start_ns
        self.file = base / "case.toml"
        self.ports = tls.ports(5)
        self.d.update(
            ports=self.ports,
            config={key: config(self.ports, key) for key in ("A", "B")},
            clients=[],
            origins=[],
            probes=[],
            sources=[],
            events=[],
            samples=[],
            metrics={},
            cli=[],
        )
        self.kubio = data["plan"]["files"]["kubio"]["path"]
        self.origin = data["plan"]["files"]["origin"]["path"]
        self.ids = itertools.count(1)
        self.procs = {}
        self.threads = []
        self.errors = []
        self.stop = threading.Event()
        self.d.update(logs=[], marker_leaks=0)

    def now(self):
        return (time.monotonic_ns() - self.start_ns) // 1000

    def record(self, label):
        stamp = self.now()
        self.d["events"].append({"name": label, "at_us": stamp})
        return stamp

    def launch(self, name):
        port = self.ports[ORIGINS.index(name) + 2]
        details = {"name": name, "launch_us": self.now(), "port": port}
        self.d["sources"].append(details)
        p = subprocess.Popen(
            [self.origin, "-port", str(port)],
            cwd=self.base,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "TOKIO_WORKER_THREADS": "1", "M21_NAME": name},
        )
        details["pid"] = p.pid
        self.procs[name] = (p, details, None)
        self.cleanup.callback(self.kill, name)
        require(
            select.select([p.stdout], [], [], 1)[0] and p.stdout.readline().strip() == f"{IP}:{port}".encode(),
            "origin did not bind",
        )
        details["listen_us"] = self.now()

        def collect():
            try:
                for line in p.stdout:
                    seen = self.now()
                    row = json.loads(line)
                    row.update(origin=name, pid=p.pid, seen_us=seen)
                    self.d["probes" if row["event"] == "probe" else "origins"].append(row)
            except (OSError, ValueError) as err:
                self.errors.append(err)

        reader = threading.Thread(target=collect, daemon=True)
        self.procs[name] = (p, details, reader)
        reader.start()
        return details["listen_us"]

    def kill(self, name):
        if name not in self.procs:
            return
        proc, details, reader = self.procs.pop(name)
        details["stop_us"] = self.now()
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=0.5)
        details.update(exit_us=self.now(), exit=proc.returncode)
        if reader:
            reader.join(timeout=0.5)
            require(not reader.is_alive(), "origin reader leak")
        proc.stdout.close()

    def cli(self, verb, ok=True):
        begin = self.now()
        event = subprocess.run(
            [self.kubio, verb, "-c", str(self.file)], capture_output=True, timeout=2, check=False
        )
        self.d["cli"].append({"verb": verb, "start_us": begin, "end_us": self.now(), "exit": event.returncode})
        require(
            (event.returncode == 0) == ok and MARKER.encode() not in event.stdout + event.stderr, f"cli {verb}"
        )

    def certificate(self, revision):
        with tls.tls(self.ports[1], HOST, self.base / revision / "ca.pem") as conn:
            return hashlib.sha256(conn.getpeercert(binary_form=True)).hexdigest()

    def snapshot(self, label=""):
        if self.errors:
            raise self.errors[0]
        begin = self.now()
        s = json.loads(control(self.file, "status"))
        row = {"at_us": begin, "end_us": self.now(), "status": s}
        if label:
            row.update(label=label, **proc_state(self.proc))
        self.d["samples"].append(row)
        return s

    def metrics(self, label):
        self.d["metrics"][label] = {"at_us": self.now(), "text": control(self.file, "metrics")}

    def until(self, label, predicate, bound_ms=HEALTH_BOUND_MS, start=None):
        end = (start if start is not None else self.now()) + bound_ms * 1000
        while self.now() <= end:
            s = self.snapshot()
            if predicate(s):
                self.record(label)
                self.d["samples"][-1].update(label=label, **proc_state(self.proc))
                self.metrics(label)
                return s
            time.sleep(0.01)
        raise TimeoutError(label)

    def normal(self, label, after, origins):
        def predicate(_):
            healthy = []
            control_ok = []
            for r in self.d["clients"].copy():
                if r["kind"] != "get" or r["start_us"] < after:
                    continue
                rows = healthy if r["service"] == "S" else control_ok
                if r["status"] == 200:
                    rows.append(r)
                else:
                    rows.clear()
            return (
                len(healthy) >= NORMAL
                and {x["origin"] for x in healthy[-NORMAL:]} == set(origins)
                and len(control_ok) >= NORMAL
            )

        self.until(label, predicate, HEALTH_BOUND_MS + 1000, after)

    def lane(self, service):
        try:
            with contextlib.closing(http.client.HTTPConnection(IP, self.ports[0], timeout=1)) as conn:
                while not self.stop.is_set():
                    seq = next(self.ids)
                    row = {"service": service, "id": seq, "kind": "get", "start_us": self.now()}
                    response, head = start_request(conn, seq, "/" + service.lower())
                    body = response.read()
                    row.update(head, end_us=self.now())
                    if response.status == 200:
                        name, rev, echo = body.decode().split(":")
                        require(
                            rev == head["revision"] and int(echo) == seq and name in ORIGINS,
                            "mismatched origin response",
                        )
                        row["origin"] = name
                    self.d["clients"].append(row)
                    self.stop.wait(PACING_MS / 1000)
        except (ValueError, TypeError, AttributeError, OSError, http.client.HTTPException) as err:
            self.errors.append(err)

    def stop_lanes(self):
        self.stop.set()
        for t in self.threads:
            t.join(timeout=1.3)
            require(not t.is_alive(), "request lane leak")

    def logs(self):
        try:
            for line in self.proc.stderr:
                seen = self.now()
                if MARKER.encode() in line or b"PRIVATE KEY" in line:
                    self.d["marker_leaks"] += 1
                    continue
                row = json.loads(line)
                row["seen_us"] = seen
                self.d["logs"].append(row)
        except (ValueError, OSError) as err:
            self.errors.append(err)

    def reap(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.d["exit"] = self.proc.wait(timeout=1)
        self.d["reaped_us"] = self.now()
        self.log_thread.join(timeout=1)
        require(not self.log_thread.is_alive(), "log reader leak")
        self.proc.stderr.close()

    def start(self):
        for rev in ("A", "B"):
            (self.base / rev).mkdir()
            tls.openssl(self.base / rev)
        for name in ORIGINS:
            self.launch(name)
        self.file.write_text(self.d["config"]["A"])
        self.cli("check")
        self.proc = subprocess.Popen(
            [self.kubio, "run", "-c", str(self.file)],
            cwd=self.base,
            stderr=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
        )
        self.log_thread = threading.Thread(target=self.logs, daemon=True)
        self.log_thread.start()
        self.cleanup.callback(self.reap)
        self.d["pid"] = self.proc.pid
        tls.wait_for(lambda: self.snapshot()["ready"], seconds=2)
        self.cli("status")
        self.cli("metrics")
        self.d["certificates"] = [self.certificate("A")]
        self.until("ready", lambda s: s["state"] == "ready" and s["generation"] == 1)
        first = Feed(self, "baseline", "A")
        self.cleanup.callback(self.stop_lanes)
        for name in ("S", "T"):
            thread = threading.Thread(target=self.lane, args=(name,), daemon=True)
            thread.start()
            self.threads.append(thread)
        self.normal("healthy", 0, ["O1", "O2"])
        return first

    def switch(self, rev, label):
        self.file.write_text(self.d["config"][rev])
        self.cli("check")
        self.record(label + "-begin")
        self.cli("reload")
        when = self.record(label)
        self.d["certificates"].append(self.certificate(rev))
        return when

    def run(self):
        baseline = self.start()
        down = self.record("O1-down")
        self.kill("O1")
        o2_only = [[False, True], [True]]
        self.until("O1-excluded", lambda s: s["targets"] == o2_only, start=down)
        self.normal("only-O2", self.now(), ["O2"])
        baseline.tick()

        # The new key pair is already available. A syntax error must block all changes.
        self.file.write_text(self.d["config"]["B"] + "\n[invalid\n")
        self.cli("check", ok=False)
        self.cli("reload", ok=False)
        self.until("reload-refused", lambda s: s["generation"] == 1 and s["reload_failure_total"] == 1)
        self.d["certificates"].append(self.certificate("A"))
        self.normal("still-A", self.now(), ["O2"])
        new = self.switch("B", "reload-B")
        self.until("B-live", lambda s: s["targets"] == o2_only and s["generation"] == 2)
        self.normal("B-routed", new, ["O2"])
        baseline.tick()
        baseline.release()
        self.until("A-retired", lambda s: s["retired_generations"] == 0)

        outage = Feed(self, "outage", "B")
        down = self.record("O2-down")
        self.kill("O2")
        dark = self.until("S-excluded", lambda s: s["targets"] == [[False, False], [True]], start=down)
        since = self.now()

        def stable_outage(s):
            counts = Counter(
                (r["service"], r["status"]) for r in self.d["clients"].copy() if r["start_us"] >= since
            )
            return (
                counts["S", 503] >= NORMAL
                and counts["T", 200] >= NORMAL
                and s["probes_total"] >= dark["probes_total"] + 6
            )

        self.until("S-unavailable", stable_outage)
        outage.tick()

        for name, targets, live in (
            ("O1", [[True, False], [True]], ["O1"]),
            ("O2", [[True, True], [True]], ["O1", "O2"]),
        ):
            self.launch(name)
            back = self.record(name + "-back")
            self.until(name + "-ready", lambda s, t=targets: s["targets"] == t, start=back)
            self.normal(name + "-normal", self.now(), live)
        old = self.switch("A", "rollback-A")
        self.normal("A-routed", old, ["O1", "O2"])
        outage.tick()
        outage.release()
        self.stop_lanes()
        self.until(
            "quiescent",
            lambda s: (
                s["generation"] == 3
                and not any(
                    s[k]
                    for k in ("active_requests", "retired_generations", "upstream_in_use", "upstream_waiting")
                )
            ),
        )

        finite = Feed(self, "finite", "A")
        linger = Feed(self, "linger", "A")
        self.until("held", lambda s: s["active_requests"] == 2)
        drain = self.record("drain")
        self.proc.terminate()
        self.until("draining", lambda s: s["draining"] and not s["ready"])
        self.cli("reload", ok=False)
        with socket.socket() as sock:
            sock.settimeout(0.2)
            self.d["connect_during_drain"] = sock.connect_ex((IP, self.ports[0]))
        finite.release()
        self.until("one-left", lambda s: s["draining"] and s["active_requests"] == 1)
        # Continue sampling throughout grace. Stop well before control socket removal.
        while self.now() - drain < (GRACE_S * 1000 - 200) * 1000:
            require(self.snapshot()["draining"], "drain reversed")
            linger.tick()
            time.sleep(0.05)
        linger.expect_cut()
        self.proc.wait(timeout=1)
        self.record("exit")

    def finish(self):
        self.d["cleanup"] = {
            "socket_absent": not (self.base / ".kubio" / "case.toml.sock").exists(),
            "origins_exited": not self.procs and all("exit" in r for r in self.d["sources"]),
            "threads_exited": all(not t.is_alive() for t in self.threads),
            "kubio_exited": "exit" in self.d,
        }
        if self.errors:
            raise self.errors[0]


def lanes(data, service):
    return sorted(
        [r for r in data["clients"] if r["service"] == service and r["kind"] == "get"],
        key=lambda r: r["start_us"],
    )


def response_stats(rows):
    latencies = sorted(r["end_us"] - r["start_us"] for r in rows)
    require(latencies, "empty request window")
    return {
        "http": dict(Counter(str(r["status"]) for r in rows)),
        "count": len(rows),
        "median_us": median(latencies),
        "p99_us": latencies[(99 * len(rows) - 1) // 100],
        "max_us": max(latencies),
    }


def reconcile(data, state):
    # Reconcile at two quiet boundaries. Do not assume simultaneous reads during traffic.
    logs = data["logs"]
    require(data["marker_leaks"] == 0 and MARKER not in json.dumps(data), "sensitive marker")
    access = [e for e in logs if e["event"] == "access"]
    by_id = {e["request_id"]: e for e in access}
    clients = data["clients"]
    require(
        len(by_id) == len(access) == len(clients)
        and Counter(r["request_id"] for r in clients) == Counter(by_id.keys()),
        "missing or duplicate access",
    )
    ids = {r["id"]: r for r in clients}
    require(len(ids) == len(clients), "test id reuse")
    events = Counter((r["id"], r["origin"], r["event"]) for r in data["origins"])
    require(all(k in ids for k, _, _ in events), "unmatched source events")
    for r in clients:
        a = by_id[r["request_id"]]
        require(
            a["status"] == r["status"] and 0 <= a["retries"] < 2 and a["pool"] == int(r["service"] == "T"),
            "status, retry or pool mismatch",
        )
        if r["status"] != 200:
            require(a["failure"], "failure cause absent")
            continue
        origin = r["origin"]
        require(
            origin in (("O1", "O2") if r["service"] == "S" else ("O3",)) and a["target"] == int(origin == "O2"),
            "target mismatch",
        )
        require(
            events[r["id"], origin, "receive"] == 1
            and events[r["id"], origin, "complete"] == int(r["kind"] != "linger"),
            "origin event mismatch",
        )
    duplicate = sum(
        n > 1 for n in Counter(r["id"] for r in data["origins"] if r["event"] == "receive").values()
    )
    before = [r for r in clients if r["kind"] not in ("finite", "linger")]
    calls = [by_id[r["request_id"]] for r in before]
    # A retry attempted without a live target charges no actual attempt.
    retries = sum(e["retries"] for e in calls)
    attempts = sum(e["target"] is not None for e in calls) + retries
    counts = Counter(f"{e['status'] // 100}xx" for e in calls)
    expected = {
        "requests_total": len(calls),
        "completed_total": len(calls),
        "attempts_total": attempts,
        "retries_total": retries,
        "active_requests": 0,
        "reload_failure_total": 1,
        "reload_success_total": 2,
        "generation": 3,
        "rejected_total": 0,
        "retired_generations": 0,
        "upstream_in_use": 0,
        "upstream_waiting": 0,
        "log_dropped_total": 0,
        "aborted": 0,
        "active_sse": 0,
        "pools": 2,
        "upstream_queued_total": 0,
        "upstream_limit_total": 0,
        **{str(i) + "xx": counts[str(i) + "xx"] for i in range(1, 6)},
    }
    for label, expected_fields in (
        ("ready", {"requests_total": 0, "completed_total": 0, "active_requests": 0}),
        ("quiescent", expected),
        ("held", {"requests_total": len(access), "active_requests": 2, "completed_total": len(calls)}),
        ("one-left", {"requests_total": len(access), "active_requests": 1, "completed_total": len(calls) + 1}),
    ):
        metrics = dict(
            row.split()
            for row in data["metrics"][label]["text"].splitlines()
            if row.startswith("kubio_") and "{" not in row
        )
        require(
            int(metrics["kubio_request_duration_microseconds_count"]) == expected_fields["completed_total"],
            f"{label} duration histogram",
        )
        for key, value in expected_fields.items():
            require(state[label][key] == value == int(metrics[f"kubio_{key}"]), f"{label} ledger {key}")
    shutdown = [e for e in logs if e["event"] == "shutdown"]
    require(
        len(shutdown) == 1
        and shutdown[0]["forced"] == 1
        and shutdown[0]["completed"] == 1
        and shutdown[0]["requests_total"] == shutdown[0]["completed_total"] == len(access)
        and shutdown[0]["pending"] == shutdown[0]["tasks"] == shutdown[0]["log_dropped_total"] == 0
        and shutdown[0]["streams"]["sse"] == {"completed": 1, "forced": 1, "pending": 0},
        "shutdown outcomes",
    )
    reloads = [(e["generation"], e["success"]) for e in logs if e["event"] == "reload"]
    require(
        reloads[:3] == [(1, False), (2, True), (3, True)] and all(k == (3, False) for k in reloads[3:]),
        "reload outcomes",
    )
    return by_id, {
        "quiet": expected,
        "duplicate_GETs_received": duplicate,
        "access": len(access),
        "outcomes": dict(Counter(e["outcome"] for e in access)),
        "failure": dict(Counter(e["failure"] for e in access if e["failure"])),
    }


def recovery(data, events, name):
    start = events[name + "-back"]
    snapshot = events[name + "-ready"]
    route = [r for r in lanes(data, "S") if start <= r["start_us"] < events[name + "-normal"]]
    first = next(r["end_us"] for r in route if r.get("origin") == name)
    streak = []
    for row in route:
        if row["status"] != 200:
            streak.clear()
            continue
        streak.append(row)
        if len(streak) >= NORMAL and any(r.get("origin") == name for r in streak[-NORMAL:]):
            break
    require(
        len(streak) >= NORMAL and streak[-1]["end_us"] <= events[name + "-normal"],
        "insufficient recovery streak",
    )
    return {
        "ready_us": snapshot - start,
        "first_origin_success_us": first - start,
        "streak_us": streak[-1]["end_us"] - start,
        "origin_count": dict(Counter(r["origin"] for r in route if r["status"] == 200)),
    }


def audit(data):
    require(data["exit"] == 0 and all(data["cleanup"].values()), "process cleanup")
    require(data["elapsed_us"] <= data["plan"]["watchdog_s"] * 1e6, "watchdog")
    events = {e["name"]: e["at_us"] for e in data["events"]}
    state = {s["label"]: s["status"] for s in data["samples"] if "label" in s}
    require([events[k] for k in STEPS] == sorted(events[k] for k in STEPS), "event order")
    cert = data["certificates"]
    require(cert[0] == cert[1] == cert[3] != cert[2], "certificate switch")
    require(
        data["connect_during_drain"] != 0
        and state["draining"]["state"] == "draining"
        and not state["one-left"]["ready"],
        "listener still accepting",
    )
    require(
        all(
            s["status"]["ready"] and s["status"]["targets"][1] == [True]
            for s in data["samples"]
            if events["healthy"] <= s["at_us"] < events["drain"]
        ),
        "control service impaired",
    )
    for label in ("only-O2", "reload-refused", "still-A", "B-live", "B-routed"):
        require(state[label]["targets"] == [[False, True], [True]], f"exclusion lost at {label}")
    by_id, summary = reconcile(data, state)
    for r in data["clients"]:
        access = by_id[r["request_id"]]
        gen = access["generation"]
        require(gen in (1, 2, 3) and r["revision"] == "ABA"[gen - 1], "inconsistent generation")
        # Calls crossing the CLI operation may resolve on either side.
        for i, label in enumerate(("reload-B", "rollback-A"), start=1):
            if r["start_us"] >= events[label]:
                require(gen > i, "stale generation")
            if r.get("headers_us", r["end_us"]) <= events[label + "-begin"]:
                require(gen <= i, "generation advanced early")
        require(
            access["outcome"] == ("forced" if r["kind"] == "linger" else "response"),
            "unexpected terminal state",
        )
    feeds = {r["kind"]: r for r in data["clients"] if r["kind"] != "get"}
    for role, event in (("baseline", "B-routed"), ("outage", "A-routed"), ("finite", "draining")):
        r = feeds[role]
        require(
            r["headers_us"] < events[event] < r["release_us"] and r["terminal"] == "complete",
            "old generation SSE lost",
        )
    cut = feeds["linger"]["end_us"] - events["drain"]
    elapsed = events["exit"] - events["drain"]
    limits = data["plan"]["checks"]
    require(
        feeds["linger"]["terminal"] == "forced"
        and GRACE_S * 1e6 - 10000 <= cut <= elapsed <= limits["shutdown_ms"] * 1000,
        "shutdown grace",
    )
    summary.update(cut_us=cut, exit_us=elapsed, not_ready_us=events["draining"] - events["drain"])
    service = lanes(data, "S")
    control_lane = lanes(data, "T")
    for key, rows in (("S", service), ("T", control_lane)):
        require(len({r["client_port"] for r in rows}) == 1, "keep-alive interrupted")
        require(
            max(r["end_us"] - r["start_us"] for r in rows) <= limits["request_ms"] * 1000, "request deadline"
        )
        summary[key] = {
            name: response_stats([r for r in rows if events[begin] <= r["start_us"] < events[end]])
            for name, begin, end in (
                ("healthy", "ready", "O1-down"),
                ("partial", "O1-down", "O2-down"),
                ("outage", "O2-down", "O1-back"),
                ("recover", "O1-back", "quiescent"),
            )
        }
    require(all(r["status"] == 200 for r in control_lane), "T failed")
    for r in service:
        if r["status"] == 200:
            continue
        require(
            r["status"] in limits["accepted_S_outage"]
            and any(
                r["start_us"] <= events[end] and r["end_us"] >= events[start]
                for start, end in (("O1-down", "O1-excluded"), ("O2-down", "O1-ready"))
            ),
            "unexpected S error",
        )
    for name, excluded, stop in (("O1", "O1-excluded", "O2-down"), ("O2", "S-excluded", "O1-ready")):
        down = events[name + "-down"]
        detection = events[excluded] - down
        fail = [
            r["end_us"] - down for r in service if down <= r["end_us"] < events[stop] and r["status"] != 200
        ]
        result = recovery(data, events, name)
        require(
            detection <= limits["detection_ms"] * 1000
            and result["ready_us"] <= limits["reentry_ms"] * 1000
            and result["streak_us"] <= limits["streak_deadline_ms"] * 1000,
            "recovery bound",
        )
        health = next(
            e
            for e in data["logs"]
            if e["event"] == "health"
            and e["pool"] == 0
            and e["target"] == ORIGINS.index(name)
            and not e["healthy"]
        )
        result.update(
            detection_log_seen_us=health["seen_us"] - down,
            detection_cause=health["reason"],
            excluded_us=detection,
            in_flight=sum(r["start_us"] <= down <= r["end_us"] for r in service),
            first_failure_us=min(fail, default=None),
            last_failure_us=max(fail, default=None),
        )
        summary[name] = result
    unavailable = [
        r
        for r in service
        if events["S-excluded"] <= r["start_us"] < events["O1-back"] and r["end_us"] <= events["S-unavailable"]
    ]
    require(
        len(unavailable) >= NORMAL
        and all(
            r["status"] == 503
            and by_id[r["request_id"]]["failure"] == "upstream_no_healthy"
            and by_id[r["request_id"]]["target"] is None
            for r in unavailable
        ),
        "outage requests",
    )
    a, b = state["S-excluded"], state["S-unavailable"]
    n = b["probes_total"] - a["probes_total"]
    dt = events["S-unavailable"] - events["S-excluded"]
    require(
        6 <= n <= 3 * (1 + dt // (INTERVAL_MS * 1000)) + 3
        and a["retries_total"] == b["retries_total"]
        and a["upstream_queued_total"] == b["upstream_queued_total"],
        "unbounded probe or retry",
    )
    summary["dark"] = {
        "window_us": dt,
        "probes": n,
        "failed_probes": b["probe_failures_total"] - a["probe_failures_total"],
        "attempts_including_T": b["attempts_total"] - a["attempts_total"],
        "retries": 0,
        "queued": 0,
        "S": response_stats(unavailable),
    }
    return summary


def deadline(_signum, _frame):
    raise TimeoutError("rehearsal interrupted")


def execute(path, planned):
    data = {"plan": planned, "passed": False}
    start = time.monotonic_ns()
    signal.signal(signal.SIGALRM, deadline)
    signal.signal(signal.SIGTERM, deadline)
    signal.alarm(planned["watchdog_s"])
    try:
        with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as directory:
            cleanup = contextlib.ExitStack()
            run = Trial(Path(directory), data, cleanup, start)
            try:
                with cleanup:
                    run.run()
            finally:
                run.finish()
        data["elapsed_us"] = (time.monotonic_ns() - start) // 1000
        data["summary"] = audit(data)
        path.with_suffix(".svg").write_text(render(data))
        data["passed"] = True
    except BaseException as err:
        data["error"] = type(err).__name__
        raise
    finally:
        signal.alarm(0)
        data.setdefault("elapsed_us", (time.monotonic_ns() - start) // 1000)
        persist(path, data)
    return data["summary"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()
    path = args.output
    require(path.suffix == ".json" and path.parent.is_dir(), "specify a JSON file under an existing directory")
    target = path.with_suffix(".plan.json")
    svg = path.with_suffix(".svg")
    if args.check:
        data = json.loads(path.read_text())
        require(data["passed"] and data["plan"] == json.loads(target.read_text()), "plan mismatch")
        result = audit(data)
        require(result == data["summary"] and render(data) == svg.read_text(), "recompute mismatch")
    else:
        require(not path.exists() and not svg.exists(), "provide a fresh output path")
        planned = plan()
        if args.dry_run:
            require(not target.exists(), "plan exists")
            persist(target, planned)
            result = planned
        else:
            require(
                target.exists() and json.loads(target.read_text()) == planned, "run --dry-run on fresh path"
            )
            result = execute(path, planned)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
