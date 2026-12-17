"""Disposable M37 H2 orders rehearsal with a real one-request loopback front."""

import argparse
import contextlib
import http.client
import http.server
import json
import os
import signal
import socket
import ssl
import sys
import tempfile
import threading
import time
from hashlib import sha256
from pathlib import Path

import h2.connection
import h2.events

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from examples.m32.orders import GROUP, PATH, PRIVATE, USER

# The M35 harness prepares disposable keys, private control socket, loopback
# ports, process cleanup, secret scans, origin lifetime and monotonic clocks.
from examples.m35 import demo as base
from examples.m37 import replay as oracle
from examples.m37.replay import CASES, INDEX, IP, LANES, check


class Shop(base.Shop):
    def __init__(self):
        super().__init__()
        self.hold = {
            INDEX[k]: (threading.Event(), threading.Event())
            for k in ("multihop", "approving")
        }

    def handler(self, origin):
        lab = self

        class Endpoint(super().handler(origin)):
            def do_GET(self):
                if self.path == "/ready" and origin != "auth":
                    return super().do_GET()
                h = self.headers
                auth = origin == "auth"
                i = (
                    lab.by_cookie.get(h.get("Cookie"), -1)
                    if auth
                    else int(h.get("X-Order", "-1"))
                )
                stamp = lab.now()
                check(1 <= i <= len(CASES), "receipt ID")
                kind, lane = CASES[i - 1][:2]
                host = LANES[lane][1]
                get = h.get_all
                data = self.rfile.read(min(int(h.get("Content-Length", "0")), 1024))
                row = {
                    "id": i,
                    "us": stamp,
                    "method": self.command,
                    "host": get("Host") == [host]
                    and get("X-Forwarded-Host") == [host]
                    and get("X-Forwarded-Proto") == ["https"],
                    "address": [symbol(v) for v in get("X-Forwarded-For", [])],
                    "aliases": any(
                        k in h
                        for k in (
                            "Forwarded",
                            "X-Forwarded_For",
                            "X-Real-IP",
                            "CF-Connecting-IP",
                            "True-Client-IP",
                        )
                    ),
                    "bytes": len(data),
                    "user": i % 2,
                }
                if auth:
                    valid = (
                        self.command == "GET"
                        and not data
                        and "Transfer-Encoding" not in h
                        and get("X-Forwarded-Method") == ["POST"]
                        and get("X-Forwarded-Uri") == [PATH]
                        and self.path == "/verify?view=full"
                        and len(get("Cookie", [])) == 1
                        and get("Authorization") == ["Bearer " + lab.tokens[i % 2]]
                        and not any(k in h for k in (USER, GROUP, "X-Order"))
                    )
                    status = (
                        503
                        if kind == "session_fault"
                        else 403
                        if not valid or kind in ("session_denied", "session_again")
                        else 204
                    )
                    row.update(valid=valid, status=status)
                    lab.data["auth"].append(row)
                    if i in lab.hold:
                        arrived, release = lab.hold[i]
                        arrived.set()
                        check(release.wait(4), "approval timeout")
                    fields = [
                        ("Remote-User", lab.users[i % 2]),
                        ("Remote-Groups", lab.groups[i % 2]),
                    ]
                    row["reply"] = lab.now()
                    self.reply(status, fields=fields if status == 204 else ())
                else:
                    code = (
                        503
                        if origin == "A"
                        and kind in ("origin_failure", "origin_failure2")
                        else 200
                    )
                    row.update(
                        status=code,
                        target=origin,
                        revision=base.revision(get("X-Revision")),
                        body=data == lab.expected[i][3],
                        uri=self.path == "/internal/orders?view=full",
                        identity=get(USER) == [lab.users[i % 2]]
                        and get(GROUP) == [lab.groups[i % 2]],
                        clean=not any(k in h for k in PRIVATE),
                    )
                    lab.data["orders"].append(row)
                    self.reply(code, origin.encode())

            do_POST = do_GET

        return Endpoint


def symbol(value):
    return next((name for name, ip in IP.items() if ip == value), "unexpected")


def inputs(kind, address):
    if kind in ("direct_spoof", "required_direct", "old_proxy"):
        return [IP["A"]]
    if kind == "missing":
        return []
    if kind == "invalid_chain":
        return ["unknown, " + IP["next"]]
    if kind == "multihop":
        return ["untrusted, " + IP["A"], IP["next"]]
    if kind == "mapped":
        return ["::ffff:" + IP["A"]]
    return [IP[address]]


class Lane:
    def __init__(self, t, tag, stack):
        source, self.host, _ = LANES[tag]
        self.tag, self.t = tag, t
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cafile=str(t.trust))
        ctx.set_alpn_protocols(["h2"])
        raw = stack.enter_context(
            socket.create_connection(
                (base.IP, t.port), timeout=3, source_address=(IP[source], 0)
            )
        )
        self.sock = stack.enter_context(ctx.wrap_socket(raw, server_hostname=self.host))
        check(self.sock.selected_alpn_protocol() == "h2", "ALPN")
        self.conn = h2.connection.H2Connection()
        self.conn.initiate_connection()
        self.front = symbol(self.sock.getsockname()[0])
        t.data["tls"][tag] = {
            "alpn": self.sock.selected_alpn_protocol(),
            "host": self.sock.server_hostname,
            "peer": self.front,
            "port": self.sock.getsockname()[1],
            "resumed": self.sock.session_reused,
            "fingerprint": sha256(self.sock.getpeercert(binary_form=True)).hexdigest(),
        }
        self.pending = {}

    def post(self, i, headers, body, chain):
        sid = self.conn.get_next_available_stream_id()
        path = "/admin/panel" if i == INDEX["admin_denied"] else PATH
        fields = [
            (":method", "POST"),
            (":scheme", "https"),
            (":authority", self.host),
            (":path", path),
            ("content-length", str(len(body))),
            *((k.lower(), v) for k, v in headers.items()),
            *(("x-forwarded-for", v) for v in chain),
            ("x-forwarded_for", IP["C"]),
            ("forwarded", "for=unknown"),
            ("x-real-ip", IP["C"]),
            ("x-forwarded-host", "spoof.test"),
            ("x-forwarded-proto", "http"),
        ]
        self.conn.send_headers(sid, fields)
        self.conn.send_data(sid, body, end_stream=True)
        row = {
            "id": i,
            "lane": self.tag,
            "stream": sid,
            "start": self.t.lab.now(),
            "peer": self.front,
            "bytes": len(body),
            "path": path,
            "chain_hash": sha256(json.dumps(chain).encode()).hexdigest(),
        }
        self.t.data["client"].append(row)
        self.pending[sid] = (row, bytearray())
        self.sock.sendall(self.conn.data_to_send())
        return row

    def finish(self, row):
        while "end" not in row:
            data = self.sock.recv(65536)
            check(data, "missing response")
            for event in self.conn.receive_data(data):
                if isinstance(event, h2.events.ResponseReceived):
                    rec = self.pending[event.stream_id][0]
                    h = dict(event.headers)
                    rec.update(
                        status=int(h[b":status"]),
                        retry=int(h.get(b"retry-after", b"0")),
                        private=any(
                            k.lower().encode() in h for k in (*PRIVATE, USER, GROUP)
                        ),
                        no_store=b"no-store" in h.get(b"cache-control", b""),
                    )
                if isinstance(event, h2.events.DataReceived):
                    self.pending[event.stream_id][1].extend(event.data)
                    self.conn.acknowledge_received_data(
                        event.flow_controlled_length, event.stream_id
                    )
                if isinstance(event, h2.events.StreamEnded):
                    rec, body = self.pending.pop(event.stream_id)
                    rec.update(
                        end=self.t.lab.now(),
                        origin=body.decode() if body in (b"A", b"B") else None,
                    )
            self.sock.sendall(self.conn.data_to_send())
        return row


def front(lane, i, headers, body):
    class Forward(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            incoming = self.rfile.read(int(self.headers["Content-Length"]))
            # Never pass the supplied forwarding chain through this front.
            allow = {k: self.headers[k] for k in headers}
            check(
                self.path == PATH and incoming == body and allow == headers,
                "front payload",
            )
            addr = self.client_address[0]
            rec = lane.finish(lane.post(i, allow, incoming, [addr]))
            rec.update(
                front_accepted=symbol(addr),
                front_claim=symbol(self.headers["X-Forwarded-For"]),
            )
            self.send_response(rec["status"])
            self.send_header("Content-Length", "0")
            self.end_headers()

    with (
        http.server.HTTPServer((base.IP, 0), Forward) as server,
        contextlib.closing(
            http.client.HTTPConnection(
                base.IP, server.server_port, timeout=4, source_address=(IP["A"], 0)
            )
        ) as user,
    ):
        server.timeout = 2
        user.request("POST", PATH, body, headers | {"X-Forwarded-For": IP["C"]})
        server.handle_request()
        check(user.getresponse().status == 200, "local front")


class Trial(base.Trial):
    def call(self, command, **kwargs):
        result = super().call(command, **kwargs)
        if command == "status" and result and result.get("ready"):
            self.policies = result["client_policies"]
        return result

    def sample(self, name, quiet=False):
        snap = super().sample(name, quiet)
        if snap:
            snap.update(clients=self.policies)
        return snap

    def publish(self, label):
        candidate = self.root / "next.toml"
        candidate.write_text(oracle.config(self.sockets, label))
        candidate.replace(self.cfg)
        if label != "initial":
            self.call("reload", reject=label == "invalid")
            self.sample(label)

    def exercise(self):
        self.publish("initial")
        lanes = {}
        with self.run(), contextlib.ExitStack() as stack:
            for i, (kind, tag, address, *_) in enumerate(CASES, 1):
                if kind == "origin_failure2":
                    time.sleep(0.45)
                if kind == "cert_rotated":
                    self.install("new")
                    self.call("cert reload")
                    self.sample("rotated")
                    base.at(
                        self.lab,
                        self.data["client"][INDEX["origin_failure"] - 1]["end"]
                        + 1_600_000,
                    )
                    self.sample("partial")
                if kind == "same_reload":
                    self.publish("same")
                if kind == "invalid_reload":
                    self.publish("invalid")
                if kind == "refill":
                    base.at(
                        self.lab,
                        self.data["client"][INDEX["socket_front"] - 1]["end"]
                        + 6_120_000,
                    )
                if kind == "old_proxy":
                    self.publish("changed")
                if kind == "rollback":
                    self.publish("rollback")
                if tag not in lanes:
                    lanes[tag] = Lane(self, tag, stack)
                lane = lanes[tag]
                headers, body = self.lab.issue(i)
                if kind == "socket_front":
                    front(lane, i, headers, body)
                    continue
                rec = lane.post(i, headers, body, inputs(kind, address))
                if i in self.lab.hold:
                    arrived, release = self.lab.hold[i]
                    check(arrived.wait(2), "auth gate")
                    if kind == "multihop":
                        pending = rec
                        continue
                    self.publish("update")
                    release.set()
                lane.finish(rec)
                if kind == "parallel_B":
                    self.lab.hold[INDEX["multihop"]][1].set()
                    lane.finish(pending)
                if kind in (
                    "no_refund",
                    "saturated",
                    "standby",
                    "next_empty",
                    "rollback",
                ):
                    self.sample(kind + "_done")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", nargs="?", type=Path)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    plan = oracle.plan()
    if args.dry_run:
        print(json.dumps(plan, sort_keys=True))
        return
    if args.output and (args.output.exists() or args.output.is_symlink()):
        p.error("use a new output")
    kubio = Path(os.environ["KUBIO"]).resolve(strict=True)
    data = {"plan": plan, "binary": sha256(kubio.read_bytes()).hexdigest()}
    start = time.monotonic()

    def abort(*_):
        raise TimeoutError("shop deadline")

    signal.signal(signal.SIGALRM, abort)
    signal.signal(signal.SIGTERM, abort)
    signal.alarm(32)
    try:
        with tempfile.TemporaryDirectory(prefix="m37.") as folder, Shop() as lab:
            try:
                Trial(kubio, Path(folder), lab, data).exercise()
            finally:
                data["secret_hits"] = data.get("secret_hits", 0) + lab.secret_hits(
                    json.dumps(data).encode()
                )
    finally:
        signal.alarm(0)
        data["seconds"] = time.monotonic() - start
        if args.output and not data.get("secret_hits"):
            base.write(args.output, data)
    print(oracle.markdown(oracle.audit(data)))


if __name__ == "__main__":
    main()
