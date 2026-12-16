"""Loopback HTTPS lab. Synthetic credential and identity values never enter the ledger."""

import contextlib
import http.server
import json
import secrets
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "tests"))
import m27_reference as ref
from m27_reference import HOST, IP, require

import tls

TEMPLATE = HERE / "Caddyfile.in"
USER = "X-Authenticated-User"
GROUP = "X-Authenticated-Groups"
PRIVATE = ("Authorization", "Cookie", "Remote-User", "Remote-Groups", USER, GROUP)
PORTS = ["TLS", "HTTP", "AUTH", *"ABCD"]
ORDER = "/api/orders?view=full"
BACKEND = "/internal/orders?view=full"


def prepare(root):
    tls.openssl(root)
    return dict(zip(PORTS, tls.ports(len(PORTS)), strict=True))


def source(ports, targets):
    return (
        TEMPLATE.read_text()
        .replace("@TLS@", str(ports["TLS"]))
        .replace("@AUTH@", str(ports["AUTH"]))
        .replace("@TARGETS@", " ".join(f"{IP}:{ports[o]}" for o in targets))
    )


def clock():
    return time.monotonic_ns() // 1000


class Lab:
    def __init__(self, root, ports, row):
        self.root, self.ports, self.row = root, ports, row
        self.start = clock()
        self.down = ""
        self.release = threading.Event()
        self.hold = None
        self.cookies = {}
        self.ids = {}
        self.key = [secrets.token_hex(16) for _ in range(2)]
        self.tokens = [secrets.token_hex(16) for _ in range(2)]
        self.groups = [secrets.token_hex(16) for _ in range(2)]
        self.body = secrets.token_hex(16).encode()
        self.private = self.key + self.tokens + self.groups + [self.body]
        self.basic = None
        self.probe_no = dict.fromkeys("ABCD", 0)
        row.update(clients=[], auth=[], orders=[], probes=[], phases=[])

    def now(self):
        return clock() - self.start

    def handler(self, origin):
        lab = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, *_):
                pass

            def reply(self, status, data=b"", fields=(), close=False):
                self.send_response(status)
                for name, v in fields:
                    self.send_header(name, v)
                if status != 204:
                    self.send_header("Content-Length", str(len(data)))
                if close:
                    self.send_header("Connection", "close")
                self.end_headers()
                if data:
                    self.wfile.write(data)

            def do_GET(self):
                h = self.headers
                now = lab.now()
                body = self.rfile.read(min(int(h.get("Content-Length", "0")), 1024))
                if origin == "AUTH":
                    i = lab.cookies.get(h.get("Cookie"), -1)
                    path, n, authorized = lab.ids[i]
                    valid = h.get_all("Authorization") == ["Bearer " + lab.tokens[n]]
                    code = 204 if valid and authorized else 403
                    row = {
                        "id": i,
                        "us": now,
                        "status": code,
                        "user": n,
                        "uri": self.path == "/verify?view=full",
                        "forwarded": h.get_all("X-Forwarded-Uri") == [path]
                        and h.get_all("X-Forwarded-Method") == ["POST"],
                        "empty": self.command == "GET"
                        and not body
                        and "Transfer-Encoding" not in h,
                        "host": h.get_all("Host") == [HOST],
                        "input": valid and len(h.get_all("Cookie", [])) == 1,
                    }
                    lab.row["auth"].append(row)
                    fields = (
                        [("Remote-User", lab.key[n]), ("Remote-Groups", lab.groups[n])]
                        if code == 204
                        else []
                    )
                    self.reply(code, fields=fields)
                elif self.path == "/ready":
                    lab.probe_no[origin] += 1
                    code = 503 if origin in lab.down else 200
                    row = {
                        "target": origin,
                        "number": lab.probe_no[origin],
                        "us": now,
                        "method": self.command,
                        "status": code,
                        "private": any(k in h for k in (*PRIVATE, "X-Order")),
                        "empty": not body and "Transfer-Encoding" not in h,
                        "host": h.get_all("Host") == [f"{IP}:{lab.ports[origin]}"],
                        "probe": h.get_all("X-Probe") == ["kubio"],
                    }
                    lab.row["probes"].append(row)
                    self.reply(code, close=True)
                    self.connection.settimeout(1)
                    require(not self.connection.recv(1), "probe EOF")
                    row["eof"] = lab.now()
                else:
                    i = int(h.get("X-Order", "-1"))
                    path, n, _ = lab.ids[i]
                    expected = BACKEND if path == ORDER else path
                    if path.startswith("/public"):
                        identity = USER not in h and GROUP not in h
                    elif path.startswith("/staff"):
                        identity = h.get_all(USER) == [lab.basic] and GROUP not in h
                    else:
                        identity = h.get_all(USER) == [lab.key[n]] and h.get_all(
                            GROUP
                        ) == [lab.groups[n]]
                    row = {
                        "id": i,
                        "us": now,
                        "target": origin,
                        "method": self.command,
                        "uri": self.path == expected,
                        "body": body == lab.body + str(i).encode(),
                        "identity": identity,
                        "host": h.get_all("Host") == [HOST],
                        "private": any(k in h for k in PRIVATE[:4]),
                        "probe": "X-Probe" in h,
                    }
                    lab.row["orders"].append(row)
                    if i == lab.hold:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Content-Length", "2")
                        self.end_headers()
                        self.wfile.write(origin.encode())
                        require(lab.release.wait(4), "hold")
                        row["release"] = lab.now()
                        self.wfile.write(b"!")
                    else:
                        self.reply(200, origin.encode())

            do_POST = do_GET

        return Handler

    @contextlib.contextmanager
    def peers(self, targets):
        class Server(http.server.ThreadingHTTPServer):
            failed = False

            def handle_error(self, *_):
                self.failed = True

        with contextlib.ExitStack() as stack:
            servers = []
            for o in ["AUTH", *targets]:
                srv = stack.enter_context(Server((IP, self.ports[o]), self.handler(o)))
                servers.append(srv)
                threading.Thread(
                    target=srv.serve_forever, args=(0.01,), daemon=True
                ).start()
                stack.callback(srv.shutdown)
            try:
                yield
            finally:
                self.release.set()
        require(not any(s.failed for s in servers), "peer failure")

    def connect(self):
        return tls.tls(self.ports["TLS"], HOST, self.root / "ca.pem")

    def request(self, sock, path=ORDER, allow=True, hold=False):
        i = len(self.row["clients"]) + 1
        n = i % 2
        cookie = "s=" + secrets.token_hex(16)
        self.cookies[cookie] = i
        self.private.append(cookie)
        self.ids[i] = (path, n, allow)
        auth = "Bearer " + self.tokens[n]
        if path.startswith("/staff"):
            auth = self.staff if allow else auth
        headers = [("Cookie", cookie), ("Authorization", auth), ("X-Order", str(i))]
        if path.startswith("/public"):
            headers.extend((k, "untrusted") for k in PRIVATE[2:])
        row = {"id": i, "user": n, "start": self.now(), "port": sock.getsockname()[1]}
        self.row["clients"].append(row)
        if hold:
            self.hold = i
        r = ref.request(sock, path, headers, self.body + str(i).encode(), method="POST")
        data = r.read(1 if hold else None)
        row.update(
            status=r.status,
            body=data.decode()
            if data in (b"A", b"B", b"C", b"D", b"", b"upstream unavailable")
            else "other",
            end=self.now(),
        )
        if hold:
            return r
        r.close()

    def phase(self, label, down, watch, exe=None, cfg=None):
        d = {
            "label": label,
            "down": down,
            "start": self.now(),
            "begin": len(self.row["clients"]),
        }
        self.row["phases"].append(d)
        self.down = down
        if watch:

            def ready():
                return all(
                    any(
                        e["us"] > d["start"]
                        and e["target"] == o
                        and e.get("eof")
                        and e["status"] == (503 if o in down else 200)
                        for e in self.row["probes"]
                    )
                    for o in watch
                )

            tls.wait_for(ready, 1.5)
            # Probe EOF is an external bound, not the controller's commit time.
            time.sleep(0.012)
        if exe:
            s = json.loads(ref.command(self.root, exe, "status", "-c", cfg).stdout)
            d.update(
                {
                    k: s[k]
                    for k in (
                        "targets",
                        "generation",
                        "upstream_in_use",
                        "upstream_waiting",
                        "probes_total",
                    )
                }
            )
        d["sample"] = self.now()
        return d
