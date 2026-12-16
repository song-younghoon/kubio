"""Small, bounded M35 service worker. Start only through m35_hosts.py."""

import hmac
import http.client
import http.server
import json
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from m22_hosts import NS, addr, check, digest

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/m35"
sys.path.insert(0, str(EXAMPLE))
from workload import pattern

ORDERS = "/api/orders?view=full"
PAGE = b"synthetic orders\n"
MIX = pattern()


def material(folder):
    """One ephemeral test leaf, pinned by the client. No CA installation."""
    folder.mkdir(mode=0o700)
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-days",
            "1",
            "-keyout",
            "leaf.key",
            "-out",
            "leaf.pem",
            "-subj",
            "/CN=orders.test",
            "-addext",
            "subjectAltName=DNS:orders.test,DNS:other.test",
            "-addext",
            "basicConstraints=critical,CA:FALSE",
            "-addext",
            "keyUsage=critical,digitalSignature",
            "-addext",
            "extendedKeyUsage=serverAuth",
        ],
        check=True,
        cwd=folder,
        stderr=subprocess.PIPE,
        timeout=4,
    )
    (folder / "seed").write_bytes(secrets.token_bytes(32))
    (folder / "seed").chmod(0o600)
    return {
        "cert_sha256": digest(folder / "leaf.pem"),
        "session_seed_sha256": digest(folder / "seed"),
    }


def config(m):
    p, o = m["proxy"], m["origin"]
    conf = (EXAMPLE / "orders.toml.in").read_text()
    for key, value in {
        "FIRST": addr(o),
        "SECOND": addr(dict(o, port=o["second_port"])),
        "AUTH": addr(m["auth"]),
        "HTTP": addr(dict(p, port=p["http_port"])),
        "HTTPS": addr(p),
    }.items():
        conf = conf.replace("@" + key + "@", value)
    return conf


def stage(base, source, role, m):
    if role in ("client", "auth"):
        check(
            digest(source / "seed") == m["session_seed_sha256"]
            and (source / "seed").stat().st_size == 32,
            "session fixture",
        )
        check(not (source / "seed").stat().st_mode & 0o077, "seed permissions")
        (base / "seed").write_bytes((source / "seed").read_bytes())
    if role in ("client", "proxy"):
        check(digest(source / "leaf.pem") == m["cert_sha256"], "TLS fixture")
        (base / "leaf.pem").write_bytes((source / "leaf.pem").read_bytes())
    if role == "proxy":
        check(not (source / "leaf.key").stat().st_mode & 0o077, "key permissions")
        for name in ("orders", "other"):
            for ext in ("pem", "key"):
                (base / f"{name}.{ext}").write_bytes(
                    (source / f"leaf.{ext}").read_bytes()
                )
        (base / "public").mkdir()
        (base / "public/index.html").write_bytes(PAGE)


def ticket(seed, i):
    return hmac.digest(seed, str(i).encode(), "sha256").hex()


def kind(i):
    return "sse" if i == -1 else MIX[i % 100]


def method(i):
    return "POST" if kind(i) == "post" else "GET"


def body(i):
    return f"order-{i}".encode() if kind(i) == "post" else b""


def serve(m, role):
    host = m[role]
    seed = Path("seed").read_bytes() if role == "auth" else None
    record = []
    done = threading.Event()

    class Fixture(http.server.ThreadingHTTPServer):
        def verify_request(self, request, address):
            return address[0] == m["proxy"]["ip"]

        def handle_error(self, *_):
            record.append({"invalid": True})

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True
        timeout = 10

        def log_message(self, *_):
            pass

        def send(self, status, data=b"", headers=None):
            self.send_response(status)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            if status != 204:
                self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            now = time.time_ns()
            h = self.headers
            if self.path == "/probe":
                self.send(200, b"probe")
                return
            if self.path == "/ready" and role == "origin":
                record.append({"probe": self.server.label, "utc": now})
                self.send(200, b"ok")
                return
            if role == "auth":
                i = int(h["Cookie"].split(".", 1)[0].removeprefix("s="))
                key = ticket(seed, i)
                valid = (
                    self.command == "GET"
                    and self.path == "/verify?view=full"
                    and h.get("X-Forwarded-Uri") == ORDERS
                    and h.get("X-Forwarded-Method") == method(i)
                    and h.get_all("Cookie") == [f"s={i}.{key}"]
                    and h.get_all("Authorization") == [f"Bearer {key}"]
                )
                status = 204 if valid and kind(i) != "deny" else 403
                record.append({"i": i, "valid": valid, "status": status, "utc": now})
                self.send(
                    status,
                    headers={"Remote-User": str(i % 2), "Remote-Groups": "staff"}
                    if status == 204
                    else {},
                )
            else:
                i = int(h["X-Order"])
                n = int(h.get("Content-length", "0"))
                valid = (
                    self.path == "/internal/orders?view=full"
                    and self.command == method(i)
                    and 0 <= n <= 64
                    and (self.rfile.read(n) if n else b"") == body(i)
                    and h.get_all("X-Authenticated-User") == [str(i % 2)]
                    and h.get_all("X-Authenticated-Groups") == ["staff"]
                    and h.get("X-Revision") == "v1"
                    and not {"authorization", "cookie"} & {k.lower() for k in h}
                )
                record.append(
                    {"i": i, "valid": valid, "origin": self.server.label, "utc": now}
                )
                if i == -1:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for _ in range(2):
                        data = b"data: live\n\n"
                        self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
                        if done.wait(2.5):
                            return
                    self.wfile.write(b"0\r\n\r\n")
                else:
                    self.send(200 if valid else 400, self.server.label.encode())

        do_POST = do_GET

    for label, port in [("A", host["port"])] + (
        [("B", host["second_port"])] if role == "origin" else []
    ):
        srv = Fixture((host["ip"], port), Handler)
        srv.label = label
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    emit("ready")
    check(input() == "stop", "stop command")
    done.set()
    emit("receipts", rows=record)


def emit(event, **data):
    print(json.dumps(dict(event=event, **data)), flush=True)


def connect(m):
    p = m["proxy"]
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations("leaf.pem")
    ctx.set_alpn_protocols(["http/1.1"])
    raw = socket.create_connection((p["ip"], p["port"]), timeout=4)
    # We set the TLS peer explicitly and bypass HTTPConnection.connect().
    # Keep its TCP_NODELAY behavior for separate header and POST writes.
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    check(raw.getsockname()[0] == m["client"]["ip"], "source IP")
    conn = http.client.HTTPConnection("orders.test")
    conn.sock = ctx.wrap_socket(raw, server_hostname="orders.test")
    check(conn.sock.selected_alpn_protocol() == "http/1.1", "ALPN")
    return conn


def client(m):
    n = m["service_rps"]
    seed = Path("seed").read_bytes()

    def request(conn, i):
        headers = {"Host": "orders.test", "X-Order": str(i)}
        path = {"static": "/index.html", "public": "/public"}.get(kind(i), ORDERS)
        if path == ORDERS:
            key = ticket(seed, i)
            headers.update(Cookie=f"s={i}.{key}", Authorization=f"Bearer {key}")
        check(conn.sock is not None, "connection reuse")
        conn.request(method(i), path, body(i) or None, headers)
        return conn.getresponse()

    stream = connect(m)
    res = request(stream, -1)
    check(res.status == 200 and res.read(12) == b"data: live\n\n", "SSE open")
    sockets = [connect(m) for _ in range(4)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        for start, seconds in [(0, 1), (n, 3)]:
            if start:
                check(input() == "go", "go command")
            zero = time.monotonic_ns()

            def lane(index, seconds=seconds, start=start, zero=zero):
                rows = []
                for j in range(index, n * seconds, 4):
                    i = j + start
                    due = j * NS // n
                    time.sleep(max(0, (zero + due - time.monotonic_ns()) / NS))
                    launch = time.monotonic_ns() - zero
                    r = request(sockets[index], i)
                    data = r.read(4096)
                    want = {"deny": b"", "static": PAGE, "public": b"ok"}.get(
                        kind(i), b"A"
                    )
                    rows.append(
                        [
                            i,
                            due,
                            launch,
                            time.monotonic_ns() - zero,
                            r.status,
                            data == want,
                        ]
                    )
                return rows

            result = sorted(x for group in pool.map(lane, range(4)) for x in group)
            time.sleep(max(0, seconds - (time.monotonic_ns() - zero) / NS))
            elapsed = time.monotonic_ns() - zero
            if start:
                emit("done", elapsed_ns=elapsed)
            emit("result" if start else "ready", rows=result, elapsed_ns=elapsed)
    check(input() == "stop", "stop command")
    check(res.read(12) == b"data: live\n\n", "SSE continuity")
    emit("sse", ok=True)


def verify(rows, n):
    client = rows["client"]
    check(client["sse"] == {"event": "sse", "ok": True}, "SSE")
    for key, count, offset in [("warmup", n, 0), ("metrics", 3 * n, n)]:
        records = client[key]["rows"]
        check(
            len(records) == count
            and client[key]["event"] == ("ready" if not offset else "result"),
            "generator",
        )
        for j, (i, t0, t1, t2, status, valid) in enumerate(records):
            check(
                i == j + offset
                and t0 == j * NS // n
                and t0 <= t1 <= t2 <= client[key]["elapsed_ns"]
                and valid is True
                and status == (403 if kind(i) == "deny" else 200),
                "service response",
            )
    probes = Counter()
    actual = {}
    for role in ("origin", "auth"):
        expected = [
            i
            for i in range(-1, n * 4)
            if kind(i)
            in (
                ("sse", "get", "post", "deny")
                if role == "auth"
                else ("sse", "get", "post")
            )
        ]
        receipts = rows[role]["receipts"]
        check(receipts["event"] == "receipts", "receipt phase")
        ids = []
        for item in receipts["rows"]:
            if "probe" in item and role == "origin":
                probes[item["probe"]] += 1
                continue
            i = item["i"]
            ids.append(i)
            check(
                item["valid"] is True
                and (
                    item["origin"] == "A"
                    if role == "origin"
                    else item["status"] == (403 if kind(i) == "deny" else 204)
                ),
                "origin decision",
            )
            if i >= n:
                check(
                    rows[role]["first"]["utc"]
                    <= item["utc"]
                    <= rows[role]["last"]["utc"],
                    "receipt outside resource window",
                )
        check(sorted(ids) == expected, "missing, unexpected or repeated origin request")
        actual[role] = sum(i >= n for i in ids)
    check(set(probes) == {"A", "B"}, "two active upstreams")
    routes = {}
    for name in sorted(set(MIX)):
        latencies = sorted(
            (t2 - t0) / 1e6 for i, t0, t1, t2, *_ in records if kind(i) == name
        )
        routes[name] = dict(
            n=len(latencies),
            **{
                f"p{p}_ms": latencies[(len(latencies) * p + 99) // 100 - 1]
                for p in (50, 95, 99)
            },
        )
    return {
        "routes": routes,
        "ok": 3 * n - routes["deny"]["n"],
        "expected_denied": routes["deny"]["n"],
        "receipts": actual,
        "health": dict(probes),
        "separate_sse": 1,
    }


if __name__ == "__main__":
    from m35_hosts import validate

    manifest = json.loads(Path("fixture.json").read_text())
    validate(manifest, manifest["run"] == "local-practice")
    check(
        manifest["approved"] or manifest["run"] == "local-practice",
        "unauthorized fixture",
    )
    if sys.argv[1] == "client":
        client(manifest)
    else:
        serve(manifest, sys.argv[1])
