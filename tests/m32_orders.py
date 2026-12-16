"""Verify P17 isolation during HTTP-01 renewal, with no public issuer or Caddy."""

import argparse
import contextlib
import hashlib
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import h2.connection
import h2.events
import m32_order_audit as oracle
from m32_pebble import pebble

from tls import ports

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/m32"
sys.path.insert(0, str(EXAMPLE))
from orders import GROUP, IP, PATH, USER, Peers

HOST = "orders.test"
WINDOW = oracle.WINDOW
require = oracle.require


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def plan(kubio):
    return {
        "schema": "kubio.m32.orders.v1",
        "tools": {
            k: {"path": str(v), "sha256": sha(v)}
            for k, v in {
                "kubio": kubio,
                "pebble": Path(os.environ["PEBBLE"]),
                "challtestsrv": Path(os.environ["CHALLTESTSRV"]),
            }.items()
        },
        "files": {
            str(p.relative_to(ROOT)): sha(p)
            for p in (
                EXAMPLE / "orders.toml.in",
                EXAMPLE / "orders.py",
                Path(__file__).resolve(),
                ROOT / "tests/m32_order_audit.py",
                ROOT / "tests/m32_pebble.py",
            )
        },
        "expected": oracle.expected(),
        "cap_s": 55,
        "estimate_s": {
            "prepare_and_cleanup": 6,
            "http01_and_orders": 30,
            "controls": 10,
        },
    }


def until(predicate, seconds, label):
    stop = time.monotonic() + seconds
    while time.monotonic() < stop:
        if value := predicate():
            return value
        time.sleep(0.04)
    raise TimeoutError(label)


def at(lab, us):
    time.sleep(max(0, us - lab.now()) / 1_000_000)


class Client:
    """Dedicated, verified TLS session. No shared client context or resumption."""

    def __init__(self, port, trust, lab, tag, row):
        ctx = ssl.create_default_context(cafile=str(trust))
        ctx.set_alpn_protocols(["h2"])
        self.sock = ctx.wrap_socket(
            socket.create_connection((IP, port), timeout=3), server_hostname=HOST
        )
        self.lab, self.tag = lab, tag
        self.connection = h2.connection.H2Connection()
        self.connection.initiate_connection()
        self.responses = {}
        der = self.sock.getpeercert(binary_form=True)
        peer = self.sock.getpeercert()
        row["tls"][tag] = {
            "fingerprint": hashlib.sha256(der).hexdigest(),
            "from": ssl.cert_time_to_seconds(peer["notBefore"]),
            "until": ssl.cert_time_to_seconds(peer["notAfter"]),
            "host": self.sock.server_hostname,
            "alpn": self.sock.selected_alpn_protocol(),
            "port": self.sock.getsockname()[1],
            "resumed": self.sock.session_reused,
            "utc": time.time(),
            "us": lab.now(),
        }
        self.row = row
        require(self.sock.selected_alpn_protocol() == "h2", "h2")
        self.flush()

    def flush(self):
        self.sock.sendall(self.connection.data_to_send())

    def read(self, stream_id, partial=False):
        item = self.responses[stream_id]
        while not item["ended"] and not (partial and item["body"]):
            data = self.sock.recv(65536)
            require(data, "incomplete stream")
            for ev in self.connection.receive_data(data):
                if isinstance(ev, h2.events.ResponseReceived):
                    got = dict(ev.headers)
                    target = self.responses[ev.stream_id]
                    target["status"] = int(got[b":status"])
                    target["headers"] = self.lab.now()
                    target["private"] = any(
                        k.lower().encode() in got
                        for k in (USER, GROUP, "Authorization", "Cookie")
                    )
                    target["sse"] = got.get(b"content-type") == b"text/event-stream"
                if isinstance(ev, h2.events.DataReceived):
                    self.responses[ev.stream_id]["body"].extend(ev.data)
                    self.connection.acknowledge_received_data(
                        ev.flow_controlled_length, ev.stream_id
                    )
                if isinstance(ev, h2.events.StreamEnded):
                    self.responses[ev.stream_id]["ended"] = self.lab.now()
                require(
                    not isinstance(
                        ev, (h2.events.ConnectionTerminated, h2.events.StreamReset)
                    ),
                    "h2 aborted",
                )
            self.flush()
        return item

    def send(self, i, code=200, *, stream=False, deny=False):
        headers, body = self.lab.issue(i, status=code, deny=deny, stream=stream)
        stream_id = self.connection.get_next_available_stream_id()
        method = "GET" if stream else "POST"
        fields = [
            (":method", method),
            (":scheme", "https"),
            (":authority", HOST),
            (":path", PATH),
            ("content-length", str(len(body))),
            *((name.lower(), v) for name, v in headers.items()),
        ]
        self.responses[stream_id] = {"body": bytearray(), "ended": 0}
        rec = {"id": i, "conn": self.tag, "stream": stream_id, "start": self.lab.now()}
        self.connection.send_headers(stream_id, fields, end_stream=stream)
        if body:
            self.connection.send_data(stream_id, body, end_stream=True)
        self.flush()
        res = self.read(stream_id, partial=stream)
        rec.update({k: v for k, v in res.items() if k != "body"})
        rec.update(method=method, received=self.lab.now())
        if stream:
            rec["body"] = res["body"] == b"data: start\n\n" and not res["ended"]
        else:
            rec["body"] = (
                bytes(res["body"]).decode()
                if res["body"] in (b"A", b"B", b"")
                else "unexpected"
            )
        self.row["client"].append(rec)
        return rec

    def finish(self, rec):
        self.lab.stream_release.set()
        end = self.read(rec["stream"])
        rec["tail"] = end["body"] == b"data: start\n\ndata: end\n\n"
        rec["ended"] = end["ended"]

    def close(self):
        self.sock.close()


class Site:
    def __init__(self, base, kubio, lab, http, https, ca, duration):
        self.path = base / "orders.toml"
        self.kubio = kubio
        self.lab = lab
        self.port = https
        self.trust = ca.root if ca else base / ".kubio/tls/root.pem"
        self.ca = ca
        document = (
            (EXAMPLE / "orders.toml.in")
            .read_text()
            .replace("@HTTP@", str(http))
            .replace("@HTTPS@", str(https))
            .replace("@AUTHORITY@", ca.toml if ca else "")
            .replace("@FIRST@", str(lab.ports["A"]))
            .replace("@SECOND@", str(lab.ports["B"]))
            .replace("@AUTH@", str(lab.ports["auth"]))
        )
        if duration is None:
            # The control omits precisely the three passive policy keys.
            document = "".join(
                line
                for line in document.splitlines(keepends=True)
                if not line.startswith(
                    ("fail_duration_ms =", "max_fails =", "unhealthy_status =")
                )
            )
        else:
            document = document.replace("@DURATION@", str(duration))
        if ca:
            require("https://127.0.0.1:" in ca.toml, "loopback only")
        self.path.write_text(document)
        self.data = {
            **lab.data,
            "config": sha(self.path),
            "tls": {},
            "client": [],
            "samples": {},
            "secret_hits": 0,
        }

    def cmd(self, name, *, startup=False):
        result = subprocess.run(
            [self.kubio, name, "-c", self.path],
            check=False,
            capture_output=True,
            timeout=3,
        )
        self.data["secret_hits"] += self.lab.secret_hits(result.stdout + result.stderr)
        if startup and result.returncode:
            return None
        require(result.returncode == 0, "management " + name)
        return json.loads(result.stdout) if name == "status" else True

    def sample(self, label, accept=lambda c: True):
        begin = self.lab.now()
        status = self.cmd("status", startup=True)
        if not status or not status.get("certificates"):
            return None
        cert = status["certificates"][0]
        if not accept(cert):
            return None
        finish = self.lab.now()
        row = {
            "generation": status["generation"],
            "start": begin,
            "end": finish,
            "utc": time.time(),
            "active": status["active_requests"],
            "in_use": status["upstream_in_use"],
            "retired": status["retired_generations"],
            "waiting": status["upstream_waiting"],
            "healthy": status["targets"][0],
            "policy": status["passive_policies"][0],
            "cert": {
                k: cert[k]
                for k in (
                    "site",
                    "host",
                    "source",
                    "available",
                    "not_before",
                    "not_after",
                    "fingerprint_sha256",
                    "version",
                    "renew_at",
                    "successes",
                    "failures",
                )
            },
        }
        if self.ca:
            row["ca"] = self.ca.counts()
        self.data["samples"][label] = row
        return row

    @contextlib.contextmanager
    def run(self):
        self.cmd("check")
        require(sha(self.path) == self.data["config"], "check")
        proc = subprocess.Popen(
            [self.kubio, "run", "-c", self.path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            first = until(
                lambda: self.sample("initial", lambda c: c["available"]), 12, "initial"
            )
            yield first
            until(
                lambda: (
                    s
                    if (s := self.sample("quiet"))
                    and not (s["active"] or s["in_use"] or s["waiting"])
                    else None
                ),
                3,
                "quiet",
            )
            self.cmd("stop")
            require(proc.wait(timeout=5) == 0, "stop")
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            self.data["secret_hits"] += self.lab.secret_hits(proc.stderr.read())
            proc.stderr.close()

    def client(self, name):
        return contextlib.closing(
            Client(self.port, self.trust, self.lab, name, self.data)
        )

    def automatic(self):
        lab = self.lab
        with self.run() as first, self.client("old") as old:
            creds = self.ca.account()
            old.send(1)
            old.send(2, deny=True)
            # Align failures to UTC once, then use strictly monotonic intervals.
            utc = time.time()
            due = lab.now() + round((first["cert"]["renew_at"] - utc) * 1e6)
            self.data["renew_due_us"] = due
            require(5_000_000 < due - lab.now() < 21_000_000, "renewal horizon")
            at(lab, due - 4_600_000)
            old.send(3, 503)
            self.sample("first")
            at(lab, due - 3_000_000)
            old.send(4, 503)
            self.sample("excluded")
            old.send(5)
            stream = old.send(6, stream=True)
            self.sample("held")
            f1 = first["cert"]["fingerprint_sha256"]
            until(
                lambda: self.sample(
                    "renewed",
                    lambda c: c["available"] and c["fingerprint_sha256"] != f1,
                ),
                10,
                "renewal",
            )
            with self.client("new") as new:
                old.send(7)
                new.send(8)
                self.sample("both")
                old.finish(stream)
                t0 = self.data["client"][2]["headers"] + WINDOW * 1000
                t1 = self.data["client"][3]["headers"] + WINDOW * 1000
                at(lab, t0 + 420_000)
                new.send(9)
                self.sample("partial")
                at(lab, t1 + 220_000)
                new.send(10)
                self.sample("clear")
            self.data["account_reused"] = bool(creds) and self.ca.account() == creds
            self.data["config_unchanged"] = sha(self.path) == self.data["config"]

    def control(self, label):
        with self.run(), self.client("old") as client:
            start = self.lab.now()
            for i, ms in enumerate(
                [0, 300, 800, 1200, 2400, 2550 if label == "refail" else 3200], 1
            ):
                at(self.lab, start + ms * 1000)
                client.send(
                    i, 503 if i in (1, 3) or (i == 5 and label == "refail") else 200
                )
                self.sample(str(i))


def experiment(kubio, full):
    rows = {}
    for label in ["auto", "off", "main", "refail"] if full else ["auto"]:
        with tempfile.TemporaryDirectory() as tmp, Peers(HOST) as lab:
            base = Path(tmp)
            http, https = ports(2)
            context = (
                pebble(base, http, https, lifetime=22, challenge="http-01")
                if label == "auto"
                else contextlib.nullcontext()
            )
            with context as ca:
                duration = WINDOW if ca else (None if label == "off" else 2000)
                site = Site(base, kubio, lab, http, https, ca, duration)
                if ca:
                    site.automatic()
                else:
                    site.control(label)
                rows[label] = site.data
        rows[label]["secret_hits"] += lab.secret_hits(json.dumps(rows[label]).encode())
    return rows


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for dest in ["kubio", "output", "audit"]:
        p.add_argument("--" + dest, type=Path)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    if args.audit:
        print(json.dumps(oracle.audit(args.audit), sort_keys=True))
        return
    if not args.kubio:
        p.error("--kubio required")
    kubio = args.kubio.resolve()
    spec = plan(kubio)
    out = args.output
    if out:
        seal = out.with_suffix(".plan.json")
        if args.dry_run:
            with seal.open("x") as f:
                json.dump(spec, f, indent=2, sort_keys=True)
                f.write("\n")
            print("dry-run", spec["estimate_s"])
            return
        require(not out.exists() and json.loads(seal.read_text()) == spec, "dry run")
    elif args.dry_run:
        print(json.dumps(spec["estimate_s"]))
        return
    rows = experiment(kubio, out is not None)
    if out:
        with out.open("x") as f:
            json.dump(rows, f, indent=2, sort_keys=True)
            f.write("\n")
        print(json.dumps(oracle.audit(out), sort_keys=True))
    else:
        print(json.dumps(oracle.renewal(rows["auto"]), indent=2))


if __name__ == "__main__":
    main()
