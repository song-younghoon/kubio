"""Kubio-only lifecycle of an unchanged, explicitly migrated HTTPS service.

Case numbers identify all three observations without persisting the correlation
tokens. Expectations describe policy, not TOML keys or the converter's trace.
"""

import argparse
import contextlib
import http.server
import json
import os
import secrets
import tempfile
import threading
import time
from collections import Counter
from copy import deepcopy
from pathlib import Path

import m27_reference as ref
from m27_reference import HOST, IP, hits, require, sha, stage

import tls

DIRECTORY = Path(__file__).resolve().parents[1] / "examples/m29"
TEMPLATE = DIRECTORY / "Caddyfile.in"
CAP = 30
QUIET = ["start", "v2-idle", "restored-idle"]
IDLE = [
    "active_requests",
    "connections",
    "upstream_in_use",
    "upstream_waiting",
    "active_probes",
    "retired_generations",
    "upstream_open_connections",
    "auth_jobs_active",
]
# Expected generation ID, request path, verification URL, app ID and path, response.
CASES = {
    1: (1, "/api/health", None, 0, None, 200),
    2: (1, "/api/orders", "/verify-v1", 1, "/internal/orders", 200),
    3: (1, "/api/admin/job", "/verify-v1", 2, "/internal/admin", 200),
    4: (1, "/api/orders", "/verify-v1", 0, None, 403),
    5: (1, "/api/events", "/verify-v1", 1, "/api/events", 200),
    6: (1, "/api/orders", "/verify-v1", 1, "/internal/orders", 200),
    7: (2, "/api/health", "/verify-v2", 0, None, 403),
    8: (2, "/api/health", "/verify-v2", 2, "/internal/health", 200),
    9: (2, "/api/orders", "/verify-v2", 2, "/api/orders", 200),
    10: (2, "/api/orders-new", "/verify-v2", 2, "/v2/orders", 200),
    11: (2, "/api/health", "/verify-v2", 0, None, 403),
    12: (2, "/api/health", "/verify-v2", 0, None, 403),
    13: (2, "/api/orders-new", "/verify-v2", 2, "/v2/orders", 200),
    14: (2, "/api/health", "/verify-v2", 0, None, "cancel"),
    15: (2, "/api/health", "/verify-v2", 0, None, 504),
    16: (2, "/api/health", "/verify-v2", 2, "/internal/health", 200),
    17: (3, "/api/health", None, 0, None, 200),
    18: (3, "/api/orders", "/verify-v1", 1, "/internal/orders", 200),
    19: (3, "/api/orders", "/verify-v1", 0, None, "stop"),
}
POST = (2, 4, 6, 9, 10, 13, 18)
KEEP = {1, 2, 3, 4, 7, 8, 9, 10, 12, 13}
STALL = (14, 15, 19)
BODY = b"order"
EVENTS = (b"data: first\n\n", b"data: second\n\n")


def method(number):
    return "POST" if number in POST else "GET"


def plan(tools):
    return {
        "schema": "m29-life-1",
        "tools": tools,
        "sources": {
            p.name: sha(p)
            for p in (
                Path(__file__),
                TEMPLATE,
                DIRECTORY / "demo.py",
                Path(ref.__file__),
                Path(tls.__file__),
            )
        },
        "cap_s": CAP,
        "estimates_s": {
            "setup": 5,
            "generation": 3,
            "faults": 7,
            "shutdown_cleanup": 5,
        },
        "conditions": [
            "Kubio only. Generate twice, check, preserve hashes and mode 0600.",
            "One H1 connection for cases 1-4, 7-10 and 12-13. Public health becomes protected.",
            "v1 SSE 5 and waiting POST 6 finish on old policy after v2 reload.",
            "v3 check succeeds. Different grace requires restart. Reject reload. Serve v2.",
            "H2 reset 14 during auth. Default deadline 5000 ms case 15. No app.",
            "Rollback v1 at generation 3. Stop with auth pending. No app. Idle FD growth <= 1.",
        ],
        "cases": {
            str(i): {
                "generation": gen,
                "method": method(i),
                "path": path,
                "gateway": auth,
                "origin": origin,
                "uri": uri,
                "status": status,
            }
            for i, (gen, path, auth, origin, uri, status) in CASES.items()
        },
    }


def prepare(root):
    root.mkdir(mode=0o700)
    tls.openssl(root)
    ports = dict(
        zip(("TLS", "HTTP", "AUTH", "CUSTOMER", "ADMIN"), tls.ports(5), strict=True)
    )
    first = TEMPLATE.read_text()
    second = (
        first.replace("/verify-v1", "/verify-v2")
        .replace("/api/orders ", "/api/orders-new ")
        .replace("/internal/orders", "/v2/orders")
        .replace("@CUSTOMER@", "@ADMIN@")
        .replace(
            '            respond "ok" 200',
            """            route {
                forward_auth 127.0.0.1:@AUTH@ {
                    uri /verify-v2
                    copy_headers Remote-User>X-Authenticated-User Remote-Groups>X-Authenticated-Groups
                }
                request_header -Authorization
                request_header -Cookie
                rewrite * /internal/health
                reverse_proxy 127.0.0.1:@ADMIN@
            }""",
        )
    )
    # A valid, distinct migration. Reload must reject changes to server limits.
    third = first.replace("grace_period 3s", "grace_period 4s")
    for index, text in enumerate((first, second, third), 1):
        for name, port in ports.items():
            text = text.replace(f"@{name}@", str(port))
        stage(root / f"v{index}.Caddyfile", text)
    stage(root / "ports.json", json.dumps(ports))
    return ports


def clock():
    return time.monotonic_ns() // 1000


class Lab:
    def __init__(self, root, ports, row):
        self.root, self.ports, self.row = root, ports, row
        self.start = clock()
        self.client = {}
        self.session, self.token = secrets.token_hex(16), secrets.token_hex(16)
        self.identity = {
            i: (secrets.token_hex(16), secrets.token_hex(16)) for i in CASES
        }
        self.markers = {i: secrets.token_hex(16) for i in CASES}
        self.private = [self.session, self.token, *self.markers.values()]
        for pair in self.identity.values():
            self.private.extend(pair)
        self.started = {i: threading.Event() for i in CASES}
        self.closed = {i: threading.Event() for i in STALL}
        self.release = threading.Event()
        row.update(
            auth=[], business=[], clients=[], samples={}, activations=[], configs={}
        )

    def now(self):
        return clock() - self.start

    def handler(self, origin):
        lab = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_GET(self):
                path, _, marker = self.path.partition("?t=")
                i = next(k for k, v in lab.markers.items() if marker == v)
                h = self.headers
                body = self.rfile.read(min(int(h.get("Content-Length", "0")), 1024))
                row = {"id": i, "us": lab.now()}
                user, groups = lab.identity[i]
                if not origin:
                    lab.row["auth"].append(row)
                    ok = h.get_all("Cookie") == ["s=" + lab.session] and h.get_all(
                        "Authorization"
                    ) == ["Bearer " + lab.token]
                    row.update(
                        target=path
                        if path in ("/verify-v1", "/verify-v2")
                        else "other",
                        forwarded=h.get("X-Forwarded-Uri") == lab.path(i),
                        method=h.get("X-Forwarded-Method") == method(i),
                        empty=self.command == "GET"
                        and not body
                        and "Transfer-Encoding" not in h,
                        credentials_ok=ok,
                    )
                    lab.started[i].set()
                    if i in STALL:
                        self.connection.settimeout(8)
                        try:
                            require(not self.connection.recv(1), "unexpected payload")
                        except ConnectionResetError:
                            pass
                        row.update(closed_us=lab.now())
                        lab.closed[i].set()
                        return
                    if i == 6:
                        require(lab.release.wait(5), "auth gate")
                    row.update(send_us=lab.now(), status=204 if ok else 403)
                    self.send_response(row["status"])
                    if ok:
                        self.send_header("Remote-User", user)
                        self.send_header("Remote-Groups", groups)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                lab.row["business"].append(row)
                row.update(
                    origin=origin,
                    uri=path if path in {c[4] for c in CASES.values()} else "other",
                    method=self.command == method(i),
                    body=body == (BODY if i in POST else b""),
                    identity=h.get_all("X-Authenticated-User") == [user]
                    and h.get_all("X-Authenticated-Groups") == [groups],
                    credentials=sum(
                        len(h.get_all(k, [])) for k in ("Authorization", "Cookie")
                    ),
                )
                self.send_response(200)
                self.send_header("Connection", "close")
                if i == 5:
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for part, data in enumerate(EVENTS):
                        if part:
                            require(lab.release.wait(5), "SSE gate")
                            row.update(second_us=lab.now())
                        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                else:
                    self.send_header("Content-Length", "1")
                    self.end_headers()
                    self.wfile.write(str(origin).encode())

            do_POST = do_GET

        return Handler

    @contextlib.contextmanager
    def peers(self):
        class Server(http.server.ThreadingHTTPServer):
            def handle_error(self, *_):
                self.failure = True

        with contextlib.ExitStack() as stack:
            servers = []
            for origin, name in enumerate(("AUTH", "CUSTOMER", "ADMIN")):
                srv = stack.enter_context(
                    Server((IP, self.ports[name]), self.handler(origin))
                )
                srv.failure = False
                servers.append(srv)
                threading.Thread(
                    target=srv.serve_forever, args=(0.01,), daemon=True
                ).start()
                stack.callback(srv.shutdown)
            try:
                yield
            finally:
                self.release.set()
        require(not any(s.failure for s in servers), "peer I/O")

    def path(self, i):
        return f"{CASES[i][1]}?t={self.markers[i]}"

    def headers(self, i):
        if CASES[i][5] == 403 or i in (1, 17):
            return []
        return [
            ("cookie", "s=" + self.session),
            ("authorization", "Bearer " + self.token),
        ]

    def connect(self, protocol="http/1.1"):
        sock = tls.tls(self.ports["TLS"], HOST, self.root / "ca.pem", protocol)
        sock.settimeout(8)
        return sock

    def begin(self, i, sock):
        state = {"id": i, "at_us": self.now(), "local": sock.getsockname()[1]}
        self.row["clients"].append(state)
        self.client[i] = state
        return state

    def request(self, i, sock):
        c = self.begin(i, sock)
        with ref.request(
            sock,
            self.path(i),
            self.headers(i),
            BODY if i in POST else b"",
            method=method(i),
        ) as res:
            if i == 5:
                require(res.read(len(EVENTS[0])) == EVENTS[0], "initial SSE")
                c["first_us"] = self.now()
            data = res.read()
            c.update(
                status=res.status,
                end_us=self.now(),
                secret_hits=hits(data + repr(res.getheaders()).encode(), self.private),
            )
            _, path, auth, origin, uri, status = CASES[i]
            require(res.status == status and not c["secret_hits"], f"response {i}")
            if status == 200:
                expected = (
                    EVENTS[1] if i == 5 else str(origin).encode() if origin else b"ok"
                )
                require(data == expected, f"reply {i}")
            print(
                f"#{i} {method(i)} {path} → {auth or '-'} → {origin or '-'} {uri or '-'} → {res.status}"
            )

    def command(self, *args, ok=True):
        result = ref.command(self.root, *args, ok=ok)
        require(
            not hits(result.stdout + result.stderr, self.private), "command privacy"
        )
        return result

    def convert(self, cli, kubio):
        self.kubio = kubio
        self.cfg = self.root / "site.toml"
        options = [
            "--auth-input",
            "session",
            "--http-listen",
            f"{IP}:{self.ports['HTTP']}",
        ]
        for key in ("v1", "v2", "v3"):
            src = self.root / f"{key}.Caddyfile"
            self.command(cli, "inspect", src, *options, "--format", "json")
            record = self.row["configs"][key] = {"input": sha(src), "outputs": []}
            for name in (key, key + "-copy"):
                out = self.root / f"{name}.toml"
                self.command(
                    cli, "convert", src, *options, "--kubio", kubio, "--out", out
                )
                digest = sha(out)
                self.command(kubio, "check", "-c", out)
                require(
                    sha(out) == digest and out.stat().st_mode & 0o777 == 0o600,
                    "artifact",
                )
                record["outputs"].append(digest)
            require(len(set(record["outputs"])) == 1, "deterministic")
            print(f"{key} inspect, convert × 2, kubio check OK")

    def activate(self, key):
        name = key if key != "restore" else "v1-copy"
        (self.root / f"{name}.toml").replace(self.cfg)
        a = {"key": key, "us": self.now(), "sha256": sha(self.cfg)}
        require(
            a["sha256"] == self.row["configs"][name.split("-")[0]]["outputs"][0],
            "integrity",
        )
        if key != "v1":
            result = self.command(self.kubio, "reload", "-c", self.cfg, ok=key != "v3")
            a.update(rejected=bool(result.returncode), end_us=self.now())
            print(f"{key} reload {'rejected' if a['rejected'] else 'OK'}")
        self.row["activations"].append(a)

    def sample(self, key, generation, idle=False, leases=None):
        def observe():
            if not self.control.is_socket():
                return False
            d = json.loads(self.command(self.kubio, "status", "-c", self.cfg).stdout)
            if d["generation"] != generation or not d["ready"]:
                return False
            if (idle and any(d[k] for k in IDLE)) or (
                leases is not None and d["upstream_in_use"] != leases
            ):
                return False
            fields = IDLE + [
                "generation",
                "reload_failure_total",
                "upstream_opened_total",
                "upstream_closed_total",
            ]
            self.row["samples"][key] = {k: d[k] for k in fields} | {
                "us": self.now(),
                "fd": len(os.listdir(f"/proc/{self.child.pid}/fd")),
            }
            return True

        tls.wait_for(observe, 3)

    def cancel(self):
        import h2.connection

        i = 14
        with self.connect("h2") as sock:
            c = self.begin(i, sock)
            conn = h2.connection.H2Connection()
            conn.initiate_connection()
            conn.send_headers(
                1,
                [
                    (":method", method(i)),
                    (":path", self.path(i)),
                    (":scheme", "https"),
                    (":authority", HOST),
                    *self.headers(i),
                ],
                end_stream=True,
            )
            sock.sendall(conn.data_to_send())
            require(self.started[i].wait(2), "auth pending on H2")
            self.sample("pending", 2, leases=1)
            conn.reset_stream(1)
            c.update(status="cancel", end_us=self.now())
            sock.sendall(conn.data_to_send())
            require(self.closed[i].wait(2), "RST_STREAM propagates")

    def exercise(self):
        from concurrent.futures import ThreadPoolExecutor

        self.sample("start", 1, idle=True)
        with self.connect() as keep:
            for i in (1, 2, 3, 4):
                self.request(i, keep)
            with (
                self.connect() as sse,
                self.connect() as pending,
                ThreadPoolExecutor(2) as pool,
            ):
                events = pool.submit(self.request, 5, sse)
                decision = pool.submit(self.request, 6, pending)
                try:
                    tls.wait_for(lambda: self.client.get(5, {}).get("first_us"), 2)
                    require(self.started[6].wait(2), "v1 auth pending")
                    self.sample("held", 1, leases=2)
                    self.activate("v2")
                    self.sample("overlap", 2, leases=2)
                    for i in (7, 8, 9, 10):
                        self.request(i, keep)
                finally:
                    self.release.set()
                events.result()
                decision.result()
            with self.connect() as fresh:
                self.request(11, fresh)
            self.activate("v3")
            self.sample("rejected", 2)
            self.request(12, keep)
            self.request(13, keep)
        self.cancel()
        with self.connect() as timeout:
            self.request(15, timeout)
            require(self.closed[15].wait(2), "auth expired")
        # Do not race the server’s 1 ms passive cooldown after a failed GET.
        time.sleep(0.01)
        with self.connect() as recovery:
            self.request(16, recovery)
        self.sample("v2-idle", 2, idle=True)
        self.activate("restore")
        with self.connect() as fresh:
            self.request(17, fresh)
            self.request(18, fresh)
        self.sample("restored-idle", 3, idle=True)
        with self.connect() as sock:
            c = self.begin(19, sock)
            sock.sendall(
                (
                    f"GET {self.path(19)} HTTP/1.1\r\nHost: {HOST}\r\n"
                    + "".join(f"{k}: {v}\r\n" for k, v in self.headers(19))
                    + "\r\n"
                ).encode()
            )
            require(self.started[19].wait(2), "shutdown auth pending")
            self.sample("stopping", 3, leases=1)
            c.update(status="stop", end_us=self.now())
            self.command(self.kubio, "stop", "-c", self.cfg)
            require(self.closed[19].wait(5), "shutdown auth released")
            self.child.wait(timeout=5)

    def run(self, cli, kubio):
        self.convert(cli, kubio)
        self.control = self.root / ".kubio/site.toml.sock"
        self.activate("v1")
        with (
            self.peers(),
            ref.process(
                self.root, [kubio, "run", "-c", self.cfg], self.row, self.private
            ) as child,
        ):
            self.child = child
            self.exercise()
        self.row["socket_removed"] = not self.control.exists()


def verify(row):
    require(
        row["exit"] == 0
        and row["socket_removed"]
        and 0 < row["elapsed_s"] <= CAP
        and not row["secret_hits"]
        and not row["log_secret_hits"],
        "shutdown and privacy",
    )
    configs = row["configs"]
    require(
        set(configs) == {"v1", "v2", "v3"}
        and len({d["input"] for d in configs.values()}) == 3
        and len({d["outputs"][0] for d in configs.values()}) == 3
        and all(
            len(d["outputs"]) == 2 and len(set(d["outputs"])) == 1
            for d in configs.values()
        ),
        "builds",
    )
    activations = row["activations"]
    require(
        [a["key"] for a in activations] == ["v1", "v2", "v3", "restore"], "activations"
    )
    for a in activations:
        v = a["key"]
        require(
            a["sha256"] == configs["v1" if v == "restore" else v]["outputs"][0]
            and a.get("rejected", False) == (v == "v3"),
            "publication",
        )
    s = row["samples"]
    fds = [s[k]["fd"] for k in QUIET]
    require(
        max(fds) <= fds[0] + 1
        and all(
            s[k]["generation"] == gen
            and not any(s[k][field] for field in IDLE)
            and s[k]["upstream_opened_total"] == s[k]["upstream_closed_total"]
            for gen, k in enumerate(QUIET, 1)
        ),
        "idle",
    )
    for key, gen, count in (
        ("held", 1, 2),
        ("overlap", 2, 2),
        ("pending", 2, 1),
        ("stopping", 3, 1),
    ):
        require(
            s[key]["generation"] == gen
            and s[key]["active_requests"] == s[key]["upstream_in_use"] == count,
            key,
        )
    require(
        s["overlap"]["retired_generations"] == 1
        and s["rejected"]["generation"] == 2
        and s["rejected"]["reload_failure_total"] == 1,
        "generation retention",
    )

    def by_id(field, expected):
        require(
            Counter(r["id"] for r in row[field]) == Counter(expected),
            "missing or duplicate " + field,
        )
        return {r["id"]: r for r in row[field]}

    clients = by_id("clients", list(CASES))
    auth = by_id("auth", [i for i, case in CASES.items() if case[2]])
    apps = by_id("business", [i for i, case in CASES.items() if case[3]])
    require(
        len({clients[i]["local"] for i in KEEP}) == 1
        and clients[11]["local"] != clients[10]["local"],
        "H1",
    )
    for i, (gen, _, target, app, uri, status) in CASES.items():
        c = clients[i]
        lo, hi = {
            1: (s["start"]["us"], activations[1]["us"]),
            2: (s["overlap"]["us"], activations[3]["us"]),
            3: (
                s["restored-idle"]["us"] if i == 19 else activations[3]["end_us"],
                row["elapsed_s"] * 1e6 + 1000,
            ),
        }[gen]
        require(
            lo <= c["at_us"] < hi
            and c["end_us"] > c["at_us"]
            and c["status"] == status
            and not c.get("secret_hits", 0),
            f"case {i}",
        )
        if target:
            a = auth[i]
            require(
                a["forwarded"]
                and a["target"] == target
                and a["empty"]
                and a["method"]
                and a["credentials_ok"] == (status != 403)
                and c["at_us"] <= a["us"] <= c["end_us"],
                f"auth {i}",
            )
            if i in STALL:
                require("status" not in a and "send_us" not in a, f"stalled {i}")
            else:
                require(
                    a["us"] <= a["send_us"] <= c["end_us"]
                    and a["status"] == (403 if status == 403 else 204),
                    f"sent {i}",
                )
        if app:
            o = apps[i]
            require(
                o["origin"] == app
                and o["uri"] == uri
                and o["identity"]
                and not o["credentials"]
                and o["method"]
                and o["body"]
                and auth[i]["send_us"] <= o["us"] <= c["end_us"],
                f"origin {i}",
            )
    require(
        max(auth[6]["us"], clients[5]["first_us"])
        <= s["held"]["us"]
        <= activations[1]["us"]
        <= activations[1]["end_us"]
        <= s["overlap"]["us"]
        <= clients[10]["end_us"]
        <= min(apps[5]["second_us"], auth[6]["send_us"])
        and apps[5]["second_us"] <= clients[5]["end_us"]
        and clients[11]["end_us"]
        <= activations[2]["us"]
        <= activations[2]["end_us"]
        <= s["rejected"]["us"]
        <= min(clients[12]["at_us"], clients[13]["at_us"]),
        "in-flight generation and rejected reload",
    )
    deadline = (auth[15]["closed_us"] - auth[15]["us"]) / 1000
    require(
        auth[14]["us"]
        <= s["pending"]["us"]
        <= clients[14]["end_us"]
        <= auth[14]["closed_us"]
        < auth[14]["us"] + 2_000_000
        and 4900 <= deadline <= 6000
        and auth[19]["us"]
        <= s["stopping"]["us"]
        <= clients[19]["end_us"]
        <= auth[19]["closed_us"],
        "reset, deadline, stop",
    )
    return {
        "cases": len(clients),
        "auth_get": len(auth),
        "business": len(apps),
        "fd": fds,
        "auth_timeout_ms": deadline,
        "retired_at_reload": s["overlap"]["retired_generations"],
        "retired_after": s["v2-idle"]["retired_generations"],
        "generation_after_reject": s["rejected"]["generation"],
        "rollback_generation": s["restored-idle"]["generation"],
        "secret_hits": 0,
        "elapsed_s": row["elapsed_s"],
    }


def audit(path):
    seal = path.with_suffix(".plan.json")
    spec, row = json.loads(seal.read_bytes()), json.loads(path.read_bytes())
    require(spec == plan(spec["tools"]) and row["seal"] == sha(seal), "plan")
    result = verify(row)
    copy = deepcopy(row)
    copy["samples"]["rejected"]["generation"] = 3
    try:
        verify(copy)
    except ValueError:
        return result | {"generation_mutation_rejected": True}
    raise ValueError("generation mutation missed")


def exercise(path, cli, kubio, dry_run):
    cli, kubio = cli.resolve(), kubio.resolve()
    spec = plan(
        {
            k: {"path": str(p), "sha256": sha(p)}
            for k, p in (("cli", cli), ("kubio", kubio))
        }
    )
    seal = path.with_suffix(".plan.json")
    require(not path.exists(), "new output")
    if dry_run:
        stage(seal, json.dumps(spec, indent=2) + "\n")
        print(seal)
        return
    require(json.loads(seal.read_bytes()) == spec, "dry run first")
    row = {"seal": sha(seal)}
    start = clock()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "site"
        lab = Lab(root, prepare(root), row)
        try:
            lab.run(cli, kubio)
        finally:
            row["elapsed_s"] = (clock() - start) / 1e6
            row["secret_hits"] = hits(json.dumps(row).encode(), lab.private)
            require(not row["secret_hits"], "no sensitive output")
            stage(path, json.dumps(row, indent=2) + "\n")
    print(json.dumps(audit(path)))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--cli", type=Path)
    parser.add_argument("--kubio", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--audit", type=Path)
    args = parser.parse_args()
    if args.audit:
        print(json.dumps(audit(args.audit)))
    elif not (args.output and args.cli and args.kubio):
        parser.error("use --output, --cli and --kubio or --audit FILE")
    else:
        exercise(args.output, args.cli, args.kubio, args.dry_run)


if __name__ == "__main__":
    main()
