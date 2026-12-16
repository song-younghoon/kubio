"""M30 loopback-only transport, generation and admission trials. No request dump."""

import argparse
import contextlib
import http.client
import http.server
import json
import os
import secrets
import select
import socket
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import h2.connection
import h2.events
import m22_streams as wire
import m27_reference as ref
from m27_reference import CADDY, HOST, IP, hits, require, sha, stage
from m28_fault_peers import listen, unsafe
from m30_fault_verify import (
    ALL,
    BODY_BYTES,
    EVENTS,
    H2,
    IDLE,
    NATIVE,
    PAIR,
    audit,
    plan,
)

import tls


def source(ports, version):
    branches = []
    for name, candidates, policy in (
        ("orders", "CB", "first"),
        ("live", "CB" if version == 2 else "AB", "first"),
        ("mixed", "AB", "round_robin"),
    ):
        verify = "verify2" if version == 2 else "verify"
        targets = " ".join(f"{IP}:{ports[n]}" for n in candidates)
        health = (
            ""
            if name != "live"
            else """
                    health_uri /ready
                    health_interval 100ms
                    health_timeout 80ms"""
        )
        branches.append(f"""
        handle /api/{name} {{
            route {{
                forward_auth {IP}:{ports["auth"]} {{
                    uri /{verify}
                    copy_headers Remote-User>X-Authenticated-User Remote-Groups>X-Authenticated-Groups
                }}
                request_header -Authorization
                request_header -Cookie
                rewrite * /internal/{name}
                reverse_proxy {targets} {{
                    lb_policy {policy}{health}
                }}
            }}
        }}""")
    if version == 2:
        branches.reverse()
    return f"""{{
    admin off
    persist_config off
    auto_https off
    grace_period {4 if version == 3 else 3}s
    servers {{
        protocols h1 h2
    }}
}}
https://{HOST}:{ports["tls"]} {{
    bind {IP}
    tls leaf.pem leaf.key
    route {{{"".join(branches)}
        handle {{
            respond "not found" 404
        }}
    }}
}}
"""


def native(ports):
    targets = json.dumps([f"http://{IP}:{ports[k]}" for k in "AB"])
    names = sorted({c[0] for c in NATIVE.values()})
    pools = "".join(
        f"""
[upstream.{n}]
targets={targets}
balance="first"
retries=1
max_in_flight=1
header_timeout_ms={400 if n == "slow" else 3000}
{'health_path="/ready"\nhealth_interval_ms=80' if n == "slot" else ""}
"""
        for n in names
    )
    routes = "".join(
        f"""
[[site.route]]
path="/api/{n}"
rewrite="/internal/{n}"
upstream="{n}"
preserve_host=true
[site.route.forward_auth]
url="http://{IP}:{ports["auth"]}/verify"
strip_credentials=true
copy_headers={{ Remote-User="X-Authenticated-User", Remote-Groups="X-Authenticated-Groups" }}
"""
        for n in names
    )
    return f"""[server]
http_listen="{IP}:{ports["http"]}"
https_listen="{IP}:{ports["tls"]}"
{pools}
[[site]]
host="{HOST}"
tls={{cert="leaf.pem",key="leaf.key"}}
{routes}
"""


class ProxyLab:
    def __init__(self, root, ports, arm, tools, data):
        self.root, self.ports, self.arm, self.tools = root, ports, arm, tools
        self.cfg = root / ("Caddyfile" if arm == "C" else "site.toml")
        self.socket = root / ".kubio/site.toml.sock"
        self.kubio = tools["kubio"]
        self.data = data
        self.start = time.monotonic_ns()
        data.update(
            auth=[],
            business=[],
            probes=[],
            clients={},
            events={},
            samples={},
            activated=[],
            hashes={},
        )
        self.ids = {name: i for i, name in enumerate(ALL, 1)}
        self.tokens = {k: [secrets.token_hex(16) for _ in range(4)] for k in ALL}
        self.payload = {k: secrets.token_hex(16) for k in ALL}
        self.private = [v for pair in self.tokens.values() for v in pair] + list(
            self.payload.values()
        )
        self.started = {k: threading.Event() for k in ALL}
        self.release = {k: threading.Event() for k in ALL}
        self.lock = threading.Lock()
        self.up = True

    def now(self):
        return (time.monotonic_ns() - self.start) // 1000

    def ticket(self, key):
        return f"/api/{ALL[key][0]}?i={self.ids[key]}"

    def fields(self, key):
        cookie, token, _, _ = self.tokens[key]
        return [("cookie", "s=" + cookie), ("authorization", "Bearer " + token)]

    def body(self, key):
        return (
            (self.payload[key].encode() * (BODY_BYTES // 32))
            if ALL[key][1] == "POST" or key == "body-drop"
            else b""
        )

    def handler(self, origin):
        lab = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def reply(self, row, code, length=0, extra=()):
                row.update(send=lab.now(), status=code)
                self.send_response(code)
                if code != 101:
                    self.send_header("Connection", "close")
                    if length is not None:
                        self.send_header("Content-Length", str(length))
                for k, v in extra:
                    self.send_header(k, v)
                self.end_headers()

            def closed(self, row):
                try:
                    require(not self.connection.recv(1), "unexpected trailing data")
                except ConnectionResetError:
                    pass
                row["closed"] = lab.now()

            def do_GET(self):
                self.close_connection = True
                self.connection.settimeout(8)
                h = self.headers
                size = int(h.get("Content-Length", "0"))
                empty = size == 0 and "transfer-encoding" not in h
                row = {"us": lab.now(), "origin": origin}
                if self.path == "/ready":
                    require(origin != "auth", "probe destination")
                    with lab.lock:
                        probes = lab.data["probes"]
                        row.update(
                            seq=len(probes) + 1,
                            safe=self.command == "GET"
                            and empty
                            and not unsafe(h.items())
                            and h["host"] == f"{IP}:{lab.ports[origin]}",
                        )
                        probes.append(row)
                        code = 503 if origin == "A" and not lab.up else 200
                    self.reply(row, code)
                    return
                path, _, num = self.path.partition("?i=")
                i = int(num)
                key = next(k for k, n in lab.ids.items() if n == i)
                row.update(id=i, host=h["host"] == HOST, method=self.command, status=0)
                _, _, user, groups = lab.tokens[key]
                if origin == "auth":
                    lab.data["auth"].append(row)
                    row.update(
                        empty=empty,
                        original_method=h.get("x-forwarded-method"),
                        forwarded=ALL[key][0]
                        if h["x-forwarded-uri"] == lab.ticket(key)
                        else "other",
                        gateway=path[1:]
                        if path in ("/verify", "/verify2")
                        else "other",
                        credentials=all(
                            h.get_all(k) == [v] for k, v in lab.fields(key)
                        ),
                    )
                    lab.started[key].set()
                    if key == "auth-drop":
                        return
                    if key in H2 or key == "pending":
                        require(lab.release[key].wait(4), "auth gate")
                    if key == "h2-reset" or (
                        key == "auth-late"
                        and select.select([self.connection], [], [], 5.25)[0]
                    ):
                        self.closed(row)
                        return
                    if key == "auth-late":
                        code = 503
                    else:
                        code = ALL[key][2]
                    extra = (
                        [("Remote-User", user), ("Remote-Groups", groups)]
                        if code == 204
                        else []
                    )
                    if code == 302:
                        extra.append(("Location", "/local"))
                    self.reply(row, code, extra=extra)
                    return
                lab.data["business"].append(row)
                row.update(
                    path=ALL[key][0] if path == "/internal/" + ALL[key][0] else "other",
                    credentials=sum(
                        len(h.get_all(k, [])) for k in ("Cookie", "Authorization")
                    ),
                    identity=h.get_all("X-Authenticated-User") == [user]
                    and h.get_all("X-Authenticated-Groups") == [groups],
                )
                data = self.rfile.read(min(size, 16 if key == "prefix" else BODY_BYTES))
                row.update(
                    body=size == len(lab.body(key))
                    and data == lab.body(key)[: len(data)],
                    bytes=len(data),
                )
                if key in ("lost", "prefix") or (
                    key
                    in ("get", "head", "options", "post-drop", "body-drop", "ws-drop")
                    and origin == "A"
                ):
                    return
                if key == "partial":
                    self.reply(row, 200, 100)
                    self.wfile.write(b"abc")
                    time.sleep(0.08)
                    return
                if key == "deadline":
                    self.closed(row)
                    return
                if key == "slow-header":
                    time.sleep(0.25)
                if key == "ws":
                    self.reply(
                        row,
                        101,
                        extra=[
                            ("Connection", "Upgrade"),
                            ("Upgrade", "websocket"),
                            ("Sec-WebSocket-Accept", wire.ACCEPT),
                        ],
                    )
                    row["frames"] = 0
                    for _ in range(2):
                        require(wire.receive(self.rfile) == (0x81, b"ping"), "ws ping")
                        row["frames"] += 1
                        self.wfile.write(b"\x81\x04pong")
                    return
                if key in EVENTS:
                    self.reply(
                        row,
                        200,
                        None,
                        [
                            ("Content-Type", "text/event-stream"),
                            ("Transfer-Encoding", "chunked"),
                        ],
                    )
                    self.wfile.write(b"9\r\ndata: 1\n\n\r\n")
                    if key == "held-a":
                        self.closed(row)
                        return
                    require(lab.release[key].wait(5), "event gate")
                    self.wfile.write(b"9\r\ndata: 2\n\n\r\n0\r\n\r\n")
                    return
                status = 503 if key in ("busy", "five") else 200
                self.reply(row, status, 1)
                if self.command != "HEAD":
                    self.wfile.write(origin.encode())

            do_POST = do_HEAD = do_OPTIONS = do_GET

        return Handler

    def connect(self, alpn="http/1.1"):
        sock = tls.tls(self.ports["tls"], HOST, self.root / "ca.pem", alpn)
        sock.settimeout(8)
        return sock

    def client(self, key, sock):
        row = self.data["clients"][key] = {
            "id": self.ids[key],
            "us": self.now(),
            "port": sock.getsockname()[1],
        }
        return row

    def request(self, key, sock=None):
        if sock is None:
            with self.connect() as connection:
                return self.request(key, connection)
        c = self.client(key, sock)
        method = ALL[key][1]
        headers = self.fields(key)
        if key == "ws-drop":
            headers += [tuple(h.split(": ", 1)) for h in wire.UPGRADE.splitlines()]
        try:
            with ref.request(
                sock, self.ticket(key), headers, self.body(key), method=method
            ) as res:
                if key in EVENTS:
                    require(res.read(9) == b"data: 1\n\n", "SSE start")
                    c["first"] = self.now()
                    if key == "held-a":
                        require(self.release[key].wait(3), "SSE cancellation")
                        sock.shutdown(socket.SHUT_RDWR)
                        c.update(status=res.status, end=self.now())
                        return
                if method == "HEAD":
                    body = b""
                else:
                    body = res.read()
                if key in EVENTS:
                    require(body == b"data: 2\n\n", "SSE finish")
                c.update(
                    status=res.status,
                    end=self.now(),
                    secret_hits=hits(
                        repr(res.getheaders()).encode() + body, self.private
                    ),
                )
                c["echo"] = body.decode() if body in (b"A", b"B", b"C") else None
        except (
            http.client.IncompleteRead,
            http.client.RemoteDisconnected,
            ConnectionResetError,
        ) as err:
            if key != "partial":
                raise
            c.update(
                status="truncated"
                if isinstance(err, http.client.IncompleteRead)
                else "disconnect",
                end=self.now(),
            )

    def h2(self, keys):
        with self.connect("h2") as sock:
            conn = h2.connection.H2Connection()
            conn.initiate_connection()
            results = {}
            for sid, key in zip((1, 3, 5), keys):
                c = self.client(key, sock)
                conn.send_headers(
                    sid,
                    [
                        (":method", "GET"),
                        (":scheme", "https"),
                        (":authority", HOST),
                        (":path", self.ticket(key)),
                        *self.fields(key),
                    ],
                    end_stream=True,
                )
                results[sid] = (key, c, bytearray())
                sock.sendall(conn.data_to_send())
                require(self.started[key].wait(2), "start h2")
            if len(keys) == 1:
                conn.reset_stream(1)
                c.update(status="reset", end=self.now())
                sock.sendall(conn.data_to_send())
                tls.wait_for(
                    lambda: any(
                        a["id"] == c["id"] and "closed" in a for a in self.data["auth"]
                    ),
                    2,
                )
                return
            self.release[keys[-1]].set()
            while results:
                data = sock.recv(16384)
                require(data, "h2 response")
                for ev in conn.receive_data(data):
                    if isinstance(ev, h2.events.ResponseReceived):
                        _, c, _ = results[ev.stream_id]
                        c.update(
                            status=int(dict(ev.headers)[b":status"]),
                            secret_hits=hits(repr(ev.headers).encode(), self.private),
                        )
                    if isinstance(ev, h2.events.DataReceived):
                        results[ev.stream_id][2].extend(ev.data)
                    if isinstance(ev, h2.events.StreamEnded):
                        key, c, body = results.pop(ev.stream_id)
                        c.update(
                            end=self.now(),
                            echo=body.decode() if body in (b"A", b"B") else None,
                        )
                        c["secret_hits"] += hits(body, self.private)
                        if results:
                            self.release[keys[len(results) - 1]].set()
                if pending := conn.data_to_send():
                    sock.sendall(pending)

    def switch(self, up, name):
        with self.lock:
            self.data["events"][name] = t = self.now()
            self.up = up
        tls.wait_for(
            lambda: (
                sum(
                    p["us"] > t
                    and p["origin"] == "A"
                    and p.get("status") == (200 if up else 503)
                    for p in self.data["probes"]
                )
                >= 2
            ),
            2,
        )
        if self.arm == "K":
            self.sample(name, health=[up, True])

    def stream_trials(self):
        with ThreadPoolExecutor(1) as pool, self.connect() as sock:
            events = pool.submit(self.request, "sse")
            try:
                tls.wait_for(
                    lambda: self.data["clients"].get("sse", {}).get("first"), 2
                )
                c = self.client("ws", sock)
                extra = [tuple(h.split(": ", 1)) for h in wire.UPGRADE.splitlines()]
                with ref.request(
                    sock, self.ticket("ws"), self.fields("ws") + extra
                ) as reply:
                    require(reply.status == 101, "WS upgrade")
                with sock.makefile("rb") as f:
                    for n in range(2):
                        if n:
                            self.switch(False, "exclude")
                            self.request("after-down")
                        sock.sendall(wire.frame(b"ping"))
                        require(f.read(6) == b"\x81\x04pong", "WS pong")
                        c.update(frames=n + 1)
                c.update(end=self.now(), status=101)
            finally:
                self.release["sse"].set()
            events.result()
        self.switch(True, "recover")
        self.request("after-up")

    def sample(self, name, idle=False, used=None, health=None):
        def check():
            if not self.socket.is_socket():
                return False
            s = json.loads(self.cmd(self.kubio, "status", "-c", self.cfg).stdout)
            if idle and any(s[k] for k in IDLE):
                return False
            if used is not None and s["upstream_in_use"] != used:
                return False
            if health is not None and health not in s["targets"]:
                return False
            fields = IDLE + [
                "generation",
                "healthy_targets",
                "target_count",
                "targets",
                "health_inherited_total",
                "upstream_connect_refused_total",
                "upstream_limit_total",
                "upstream_header_timeout_total",
                "reload_failure_total",
                "attempts_total",
                "retries_total",
                "upstream_opened_total",
                "upstream_closed_total",
            ]
            self.data["samples"][name] = {k: s[k] for k in fields} | {
                "fd": len(os.listdir(f"/proc/{self.proc.pid}/fd")),
                "us": self.now(),
            }
            return True

        tls.wait_for(check, 2)

    def cmd(self, *args, ok=True):
        result = ref.command(self.root, *args, ok=ok)
        require(not hits(result.stdout + result.stderr, self.private), "private output")
        return result

    def activate(self, n):
        digest = self.data["hashes"][str(n)]
        replica = self.root / "copy"
        stage(replica, (self.root / f"v{n}.toml").read_text())
        replica.replace(self.cfg)
        require(sha(self.cfg) == digest, "reload input")
        result = self.cmd(self.kubio, "reload", "-c", self.cfg, ok=n != 3)
        self.data["activated"].append(
            {"version": n, "digest": digest, "rejected": bool(result.returncode)}
        )

    def generations(self):
        self.switch(False, "down")
        with self.connect() as keep:
            self.request("down", keep)
            self.activate(1)
            self.sample("same", health=[False, True])
            self.request("same", keep)
            with ThreadPoolExecutor(2) as pool:
                events = pool.submit(self.request, "overlap-sse")
                pending = pool.submit(self.request, "pending")
                try:
                    tls.wait_for(
                        lambda: (
                            self.data["clients"].get("overlap-sse", {}).get("first")
                        ),
                        2,
                    )
                    require(self.started["pending"].wait(2), "auth pending")
                    self.activate(2)
                    self.sample("overlap", used=2)
                    self.request("changed", keep)
                finally:
                    self.release["pending"].set()
                    self.release["overlap-sse"].set()
                pending.result()
                events.result()
            self.activate(3)
            self.sample("rejected")
            self.request("rejected", keep)
            self.up = True
            self.data["events"]["rollback"] = self.now()
            self.activate(1)
            self.request("rollback", keep)

    def saturation(self):
        with ThreadPoolExecutor(2) as pool:
            jobs = {}
            try:
                for key in ("held-a", "held-b"):
                    jobs[key] = pool.submit(self.request, key)
                    tls.wait_for(
                        lambda k=key: self.data["clients"].get(k, {}).get("first"), 2
                    )
                self.sample("both", used=2)
                at = self.now()
                tls.wait_for(
                    lambda: all(
                        any(
                            p["us"] > at
                            and p["origin"] == name
                            and p.get("status") == 200
                            for p in self.data["probes"]
                        )
                        for name in ("A", "B")
                    ),
                    2,
                )
                self.request("full")
                self.release["held-a"].set()
                jobs["held-a"].result()
                self.sample("one", used=1)
                self.request("released")
            finally:
                self.release["held-a"].set()
                self.release["held-b"].set()
            jobs["held-b"].result()
        for key in NATIVE:
            if NATIVE[key][0] == "slot":
                continue
            self.request(key)

    @contextlib.contextmanager
    def supervised(self, args):
        if self.arm != "C":
            with ref.process(self.root, args, self.data, self.private) as child:
                yield child
            return
        # The reference can include headers in an interrupted-response warning.
        # Do not collect those lines. Classify synthetic matches at the pipe
        # boundary and retain counts and request numbers only.
        self.data["reference_pipe"] = counter = {
            field: []
            for field in ("cookie", "authorization", "user", "group", "payload")
        }
        with subprocess.Popen(
            args,
            cwd=self.root,
            env=ref.env(self.root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        ) as child:

            def discard():
                for line in child.stdout:
                    for k, tokens in self.tokens.items():
                        for field, value in zip(
                            counter, [*tokens, self.payload[k]], strict=True
                        ):
                            if value.encode() in line:
                                counter[field].append(self.ids[k])

            drain = threading.Thread(target=discard, daemon=True)
            drain.start()
            try:
                yield child
            finally:
                child.terminate()
                try:
                    self.data["exit"] = child.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    child.kill()
                    self.data["exit"] = child.wait()
                drain.join(timeout=1)
                require(not drain.is_alive(), "reference pipe")
                self.data["log_secret_hits"] = hits(
                    json.dumps(counter).encode(), self.private
                )

    def trial(self):
        caddy = self.arm == "C"
        opt = ["--config"] if caddy else ["-c"]
        with contextlib.ExitStack() as stack:
            peers = {}
            for name in ("auth", "A", "B", "C"):
                srv = stack.enter_context(
                    http.server.ThreadingHTTPServer(
                        (IP, self.ports[name]),
                        self.handler(name),
                        bind_and_activate=False,
                    )
                )
                srv.server_bind()
                peers[name] = srv
                if name in ("A", "B") or self.arm == "N":
                    stack.enter_context(listen(srv))
            self.data["startup"] = sha(self.cfg)
            self.proc = stack.enter_context(
                self.supervised([CADDY if caddy else self.kubio, "run", *opt, self.cfg])
            )
            with tls.wait_for(lambda: self.connect(), 3):
                pass
            if not caddy:
                self.sample("start", idle=True)
            if self.arm == "N":
                self.saturation()
            else:
                self.request("auth-refused")
                stack.enter_context(listen(peers["auth"]))
                self.request("refused")
                stack.enter_context(listen(peers["C"]))
                with ThreadPoolExecutor(1) as pool:
                    late = pool.submit(self.request, "auth-late")
                    require(self.started["auth-late"].wait(2), "auth deadline")
                    for key in PAIR:
                        if PAIR[key][0] != "orders" or key in (
                            "auth-refused",
                            "refused",
                            "auth-late",
                            "after-late",
                        ):
                            continue
                        self.request(key)
                    self.h2(["h2-reset"])
                    self.h2(H2)
                    self.stream_trials()
                    late.result()
                self.request("after-late")
                if not caddy:
                    self.generations()
            if not caddy:
                self.sample("idle", idle=True)
        self.data["socket_removed"] = not self.socket.exists()


def exercise(root, tools, ledger):
    ports = dict(zip(("http", "tls", "auth", "A", "B", "C"), tls.ports(6), strict=True))
    tls.openssl(root)
    configs = ledger["configs"] = {}
    arms = ledger["arms"] = {}
    for arm in "CKN":
        lab = ProxyLab(root, ports, arm, tools, {})
        arms[arm] = lab.data
        try:
            if arm == "C":
                stage(lab.cfg, source(ports, 1))
                configs["source"] = sha(lab.cfg)
                for verb in ("adapt", "validate"):
                    lab.cmd(CADDY, verb, "--config", lab.cfg)
            elif arm == "K":
                opts = [
                    "--auth-input",
                    "session",
                    "--http-listen",
                    f"{IP}:{ports['http']}",
                ]
                for version in range(1, 4):
                    src = (
                        root / "Caddyfile"
                        if version == 1
                        else root / f"v{version}.Caddyfile"
                    )
                    if version != 1:
                        stage(src, source(ports, version))
                    configs[str(version)] = cfg = {"input": sha(src), "copies": []}
                    lab.cmd(tools["cli"], "inspect", src, *opts, "--format", "json")
                    for suffix in ("", "-copy"):
                        out = root / f"v{version}{suffix}.toml"
                        lab.cmd(
                            tools["cli"],
                            "convert",
                            src,
                            *opts,
                            "--kubio",
                            tools["kubio"],
                            "--out",
                            out,
                        )
                        digest = sha(out)
                        lab.cmd(tools["kubio"], "check", "-c", out)
                        require(
                            digest == sha(out) and out.stat().st_mode & 0o777 == 0o600,
                            "published",
                        )
                        cfg["copies"].append(digest)
                    require(len(set(cfg["copies"])) == 1, "deterministic")
                    lab.data["hashes"][str(version)] = digest
                (root / "v1-copy.toml").replace(lab.cfg)
            else:
                lab.cfg.unlink()
                stage(lab.cfg, native(ports))
                lab.cmd(tools["kubio"], "check", "-c", lab.cfg)
                configs["native"] = sha(lab.cfg)
            lab.trial()
        finally:
            require(
                not hits(json.dumps(lab.data).encode(), lab.private), "private receipt"
            )


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--audit", type=Path)
    p.add_argument("--output", type=Path)
    p.add_argument("--cli", type=Path)
    p.add_argument("--kubio", type=Path)
    p.add_argument("--dry-run", action="store_true")
    options = p.parse_args()
    if options.audit:
        print(json.dumps(audit(options.audit)))
        return
    path = options.output
    tools = {
        "cli": options.cli.resolve(),
        "kubio": options.kubio.resolve(),
        "caddy": CADDY,
    }
    require(sha(CADDY) == ref.PIN and not path.exists(), "Caddy pin, fresh output")
    seal = path.with_suffix(".plan.json")
    spec = plan({name: {"path": str(v), "sha256": sha(v)} for name, v in tools.items()})
    if options.dry_run:
        return stage(seal, json.dumps(spec, indent=2) + "\n")
    require(json.loads(seal.read_text()) == spec, "dry run")
    row = {"seal": sha(seal)}
    start = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
            exercise(Path(tmp), tools, row)
    finally:
        row["elapsed_s"] = round(time.monotonic() - start, 6)
        stage(path, json.dumps(row, indent=2) + "\n")
    print(json.dumps(audit(path)))


if __name__ == "__main__":
    main()
