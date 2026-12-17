"""M37 network edge contracts. Synthetic loopback origins and clients only."""

import argparse
import asyncio
import base64
import hashlib
import http.client
import ipaddress
import json
import os
import secrets
import select
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from m36_memory import snapshot, validate

A, B, C, V = "192.0.2.10", "192.0.2.11", "192.0.2.99", "2001:db8:42::1"
IP = {A: "A", B: "B", C: "C", V: "v6", "127.0.0.1": "peer1", "127.0.0.4": "peer4"}
SIZE = 1024
ACL = 'allow_cidrs=["192.0.2.0/24","2001:db8:42::/48"]\ndeny_cidrs=["192.0.2.99/32"]'
QUOTA = {
    "race": (8, 4),
    "basic": (1, 4),
    "legacy": (1, 4),
    "events": (1, 4),
    "ws": (1, 4),
    "capacity": (2, 2),
    "many": (1, SIZE),
    "independent": (1, 4),
}


def render(http, https, backend, user, phc):
    origin = f"http://127.0.0.1:{backend}"
    proxy = f'proxy="{origin}"'
    ok = 'respond={status=200,body="ok"}'

    def route(path, action, policy="", acl=ACL):
        match = f'path="{path}"' if path else ""
        limit = f'rate_limit="{policy}"' if policy else ""
        return f"\n[[site.route]]\n{match}\n{limit}\n{acl}\n{action}\n"

    text = f"""[server]
http_listen="127.0.0.1:{http}"
https_listen="127.0.0.1:{https}"
http3=true
[server.limits]
grace_s=1

[[site]]
host="plain.test"
tls="off"
compress=false
errors={{429="retry"}}
[site.client_ip]
trusted_proxies=["127.0.0.2/31"]
require_proxy=false
"""
    for name, (burst, clients) in QUOTA.items():
        period = 1000 if name == "capacity" else 60000
        rate = 2 if name == "capacity" else 1
        text += f"\n[site.rate_limit.{name}]\nrequests={rate}\nperiod_ms={period}\nburst={burst}\nmax_clients={clients}\n"
    text += route("/echo", proxy, acl="")
    text += route("/plain", proxy)
    text += route("", 'path_prefix="/admin"\ndescendants_only=true\n' + ok)
    text += route("", 'path_prefix="/assets"\nfiles={root="public"}')
    text += route("/legacy", proxy + f'\nforward_auth="{origin}/auth"', "legacy")
    text += route(
        "/basic", proxy + f'\nbasic_auth={{user="{user}",hash="{phc}"}}', "basic"
    )
    for path in ("ws", "events", "race", "capacity"):
        text += route("/" + path, proxy, path)
    text += route("/other-path", proxy, "race")
    text += route("/independent", proxy, "independent")
    text += route("/many", ok, "many", "")
    text += route("", 'respond={status=404,body="absent"}', acl="")
    text += """
[[site]]
host="localhost"
tls="local"
http_exceptions=["/exception"]
[site.client_ip]
trusted_proxies=["127.0.0.1/32"]
[site.rate_limit.cancel]
requests=1
period_ms=60000
burst=1
max_clients=4
"""
    text += route("/exception", proxy)
    text += route("/h3", proxy)
    text += route("/cancel", proxy, "cancel")
    text += """
[[site]]
host="direct.test"
tls="off"
[site.rate_limit.direct]
requests=1
period_ms=60000
burst=1
max_clients=4
"""
    return text + route("/direct", proxy, "direct", 'allow_cidrs=["127.0.0.1/32"]')


def cases():
    def item(
        name,
        code=200,
        xff=A,
        client="A",
        path="/echo",
        peer=2,
        host="plain.test",
        **opts,
    ):
        return dict(
            name=name,
            path=path,
            host=host,
            peer=peer,
            xff=[xff] if isinstance(xff, str) else xff,
            client=client if code < 300 or name == "origin-429" else None,
            code=code,
            **opts,
        )

    for peer in (1, 4):
        yield item(
            f"untrusted-{peer}",
            xff=["x" * 2049, ",not_an_ip"],
            peer=peer,
            client=f"peer{peer}",
            spoof=True,
        )
    yield item("trusted-lower", xff=[f"untrusted,{A}", "127.0.0.2, 127.0.0.3"])
    yield item("trusted-upper", xff=f"untrusted,{A}, 127.0.0.2,127.0.0.3", peer=3)
    yield item("nominated", 400, xff=f"{C}, {A}\t,127.0.0.2", nominate=True)
    yield item("mixed-alias", spoof=True)
    yield item("origin-429", 429)
    yield item("ipv6", xff="2001:DB8:42:0:0:0:0:1", client="v6", path="/plain")
    yield item("mapped", xff=f"::ffff:{A}, ::ffff:127.0.0.3", path="/plain")
    for name, bad in {
        "missing": [],
        "empty": "",
        "blank": f"{A}, ,127.0.0.2",
        "port": A + ":81",
        "zone": "fe80::1%lo",
        "dns": "a.test",
        "unknown": "unknown",
        "bracket": "[::1]",
        "trusted": "127.0.0.2,127.0.0.3",
    }.items():
        yield item(name, 400, bad)
    for n in (15, 16, 17):
        yield item(f"hops-{n}", 200 if n <= 16 else 431, [A] + ["127.0.0.2"] * (n - 1))
    for n in (2047, 2048, 2049):
        yield item(
            f"bytes-{n}", 200 if n <= 2048 else 431, "x" * (n - len(A) - 1) + "," + A
        )
    for i, address in enumerate((A, B, C, A)):
        yield item(
            f"alternate-{i}",
            403 if address == C else 200,
            address,
            IP[address],
            path="/plain",
            group="alternate",
        )
    yield item("post-denied", 403, C, path="/plain", post=True, group="posts")
    yield item("post-ok", path="/plain", post=True, group="posts")
    for path, code in (
        ("/admin", 404),
        ("/admin/", 403),
        ("/admin2", 404),
        ("/%61dmin/x", 403),
        ("/admin/%2f", 404),
        ("/admin/a?b=1", 403),
        ("/assets/test.css", 403),
    ):
        yield item("denied-" + path, code, C, path=path)
    yield item("mapped-denied", 403, f"::ffff:{C}", path="/admin/x")
    yield item("outside", 403, "2001:db8:43::1", path="/admin/x")
    yield item("fixed", path="/admin/")
    yield item("file", path="/assets/test.css")
    for i, (addr, code) in enumerate(
        ((C, 403), (B, 401), (B, 429), (A, 200), (A, 429))
    ):
        yield item(f"basic-{i}", code, addr, IP[addr], path="/basic", basic=i != 1)
    for i, (addr, code) in enumerate(((C, 403), (A, 200), (A, 429))):
        yield item(f"legacy-{i}", code, addr, path="/legacy", post=True, spoof=True)
    for i, (peer, code) in enumerate(((2, 403), (1, 200), (1, 429))):
        yield item(
            f"direct-{i}",
            code,
            "invalid",
            "peer1",
            path="/direct",
            peer=peer,
            host="direct.test",
            spoof=True,
        )
    for path in ("events", "ws"):
        yield item(path, 101 if path == "ws" else 200, path="/" + path)
        yield item(path + "-spent", 429, path="/" + path)
    yield item("redirect", 308, [], path="/h3", peer=1, host="localhost")
    yield item("exception-deny", 403, C, path="/exception", peer=1, host="localhost")
    yield item("exception", path="/exception", peer=1, host="localhost")
    for i, (path, address, code) in enumerate(
        (
            ("/h3", A, 200),
            ("/h3", C, 403),
            ("/cancel", A, 200),
            ("/cancel", A, 429),
            ("/h3", B, 200),
        )
    ):
        yield item(
            f"h3-{i}",
            code,
            address,
            IP[address],
            path=path,
            host="localhost",
            peer=1,
            group="h3",
        )
    for i, (addr, code) in enumerate(
        ((A, 200), (A, 200), (B, 200), (V, 503), (A, 429), (B, 200), (V, 200), (A, 200))
    ):
        yield item(
            f"capacity-{i}", code, addr, IP[addr], path="/capacity", group="capacity"
        )
    for i in range(32):
        yield item(
            f"race-{i}", 0, A if i % 2 else f"::ffff:{A}", path="/race", group="race"
        )
    yield item("shared", 429, path="/other-path")
    yield item("separate", path="/independent")


ALIASES = [
    "X-Real-IP",
    "X-Real_IP",
    "True_Client-IP",
    "CF-Connecting-IP",
    "CF_Connecting_IP",
    "Forwarded",
    "X-Forwarded_For",
    "X_Forwarded-For",
    "X_forwarded_for",
    "X-Forwarded-Proto",
    "X-Forwarded-Host",
]
SSE = b"data: one\n\ndata: two\n\n"
WS_MAGIC = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def body(name):
    return b"order-" + name.encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


class Origin(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.connection.settimeout(4)
        headers = self.headers
        auth = self.path == "/auth"
        tag = (
            headers.get("X-Forwarded-Uri", "").partition("?")[2]
            if auth
            else headers.get("X-Case")
        )
        data = self.rfile.read(int(headers.get("Content-Length", "0")))
        xff = headers.get_all("X-Forwarded-For", [])
        self.server.receipts.append(
            {
                "id": tag,
                "method": self.command,
                "path": self.path,
                "xff_count": len(xff),
                "client": IP.get(xff[0]) if xff else None,
                "aliases": sum(len(headers.get_all(k, [])) for k in ALIASES[:-2]),
                "authority": headers.get_all("X-Forwarded-Host", [])
                in (["localhost"], ["plain.test"], ["direct.test"]),
                "https": headers.get_all("X-Forwarded-Proto", []) == ["https"],
                "authorization": len(headers.get_all("Authorization", [])),
                "bytes": len(data),
                "digest": digest(data),
                "time_ns": time.monotonic_ns(),
            }
        )
        if self.path == "/ws":
            key = headers["Sec-WebSocket-Key"].encode()
            self.send_response(101)
            self.send_header("Connection", "Upgrade")
            self.send_header("Upgrade", "websocket")
            self.send_header(
                "Sec-WebSocket-Accept",
                base64.b64encode(hashlib.sha1(key + WS_MAGIC).digest()).decode(),
            )
            self.end_headers()
            for _ in range(2):
                frame = self.rfile.read(7)
                assert frame[:2] == b"\x81\x81"
                self.wfile.write(b"\x81\x01" + bytes([frame[6] ^ frame[2]]))
            self.close_connection = True
            return
        if tag == "origin-429":
            self.send_response(429)
            self.send_header("Retry-After", "360")
        else:
            self.send_response(200)
        if self.path == "/cancel":
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                for _ in range(200):
                    self.wfile.write(SSE)
                    time.sleep(0.01)
            except OSError:
                self.server.cancelled.set()
            return
        data = SSE if self.path == "/events" else b"ok"
        if data == SSE:
            self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_POST = do_GET


def h1(port, item, credential, conn=None, barrier=None):
    own = conn is None
    name = item["name"]
    src = f"127.0.0.{item['peer']}"
    if own:
        conn = http.client.HTTPConnection(
            "127.0.0.1", port, source_address=(src, 0), timeout=4
        )
    try:
        if not conn.sock:
            conn.connect()
        addr, port_id = conn.sock.getsockname()
        assert addr == src
        if barrier:
            barrier.wait(5)
        start = time.monotonic_ns()
        request = body(name) if item.get("post") else b""
        path = item["path"] + ("?" + name if item["path"] == "/legacy" else "")
        conn.putrequest(
            "POST" if request else "GET",
            path,
            skip_host=True,
            skip_accept_encoding=True,
        )
        conn.putheader("Host", item["host"])
        conn.putheader("X-Case", name)
        for value in item["xff"]:
            conn.putheader("X-Forwarded-For", value)
        if item.get("spoof"):
            for key in ALIASES:
                conn.putheader(key, "spoof")
        if item.get("nominate"):
            conn.putheader("Connection", "X-Forwarded-For")
        if item.get("basic"):
            conn.putheader("Authorization", credential)
        if path == "/ws":
            conn.putheader("Connection", "Upgrade")
            conn.putheader("Upgrade", "websocket")
            conn.putheader(
                "Sec-WebSocket-Key", base64.b64encode(secrets.token_bytes(16))
            )
            conn.putheader("Sec-WebSocket-Version", "13")
        if request:
            conn.putheader("Content-Length", str(len(request)))
        conn.endheaders(request)
        with conn.getresponse() as r:
            if r.status == 101:
                for char in b"xy":
                    mask = secrets.token_bytes(4)
                    conn.sock.sendall(b"\x81\x81" + mask + bytes([char ^ mask[0]]))
                    assert r.fp.read(3) == b"\x81\x01" + bytes([char])
                data = b"frames"
            else:
                data = r.read()
            return {
                "id": name,
                "source": item["peer"],
                "port": port_id,
                "status": r.status,
                "body": digest(data),
                "start": start,
                "end": time.monotonic_ns(),
                "retry": int(r.getheader("Retry-After", "0")),
                "no_store": "no-store" in r.getheader("Cache-Control", ""),
            }
    finally:
        if own:
            conn.close()


async def h3(port, root, calls, results):
    from aioquic.asyncio import QuicConnectionProtocol, connect
    from aioquic.h3.connection import H3Connection
    from aioquic.h3.events import DataReceived, HeadersReceived
    from aioquic.quic.configuration import QuicConfiguration
    from aioquic.quic.events import HandshakeCompleted

    class Client(QuicConnectionProtocol):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.h3 = H3Connection(self._quic)
            self.pending = {}

        def quic_event_received(self, event):
            if isinstance(event, HandshakeCompleted):
                self.alpn = event.alpn_protocol
            for item in self.h3.handle_event(event):
                if isinstance(item, (HeadersReceived, DataReceived)):
                    headers, data, done, stop = self.pending[item.stream_id]
                    if isinstance(item, HeadersReceived):
                        headers.update(item.headers)
                    elif len(data) < 128:
                        data.extend(item.data)
                    if item.stream_ended or (stop and data):
                        done.set()

    cfg = QuicConfiguration(
        is_client=True,
        alpn_protocols=["h3"],
        server_name="localhost",
        cafile=str(root),
        verify_mode=ssl.CERT_REQUIRED,
    )
    async with connect(
        "127.0.0.1", port, configuration=cfg, create_protocol=Client
    ) as client:
        assert client.alpn == "h3"
        for item in calls:
            sid = client._quic.get_next_available_stream_id()
            tag = item["name"]
            headers, data, done, cancel = client.pending[sid] = (
                {},
                bytearray(),
                asyncio.Event(),
                tag == "h3-2",
            )
            start = time.monotonic_ns()
            client.h3.send_headers(
                sid,
                [
                    (b":method", b"GET"),
                    (b":scheme", b"https"),
                    (b":authority", b"localhost"),
                    (b":path", item["path"].encode()),
                    (b"x-forwarded-for", item["xff"][0].encode()),
                    (b"x-case", tag.encode()),
                ],
                end_stream=True,
            )
            client.transmit()
            await asyncio.wait_for(done.wait(), 4)
            if cancel:
                assert data.startswith(b"data:")
                client._quic.stop_stream(sid, 0x10C)
                client.transmit()
            results.append(
                {
                    "id": tag,
                    "source": item["peer"],
                    "status": int(headers[b":status"]),
                    "start": start,
                    "end": time.monotonic_ns(),
                    "alpn": client.alpn,
                    "stream": sid,
                    "body": digest(data),
                    "cancel": cancel,
                    "retry": int(headers.get(b"retry-after", b"0")),
                    "no_store": b"no-store" in headers.get(b"cache-control", b""),
                }
            )


def admin(folder, command="status"):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(2)
        s.connect(str(folder / ".kubio/site.toml.sock"))
        s.sendall((command + "\n").encode())
        with s.makefile("rb") as f:
            assert f.readline() == b"OK\n"
            return (
                json.load(f) if command == "status" else f.read().decode().splitlines()
            )


def wait(folder, proc, quiet=False):
    for _ in range(300):
        assert proc.poll() is None, "unexpected exit"
        try:
            data = admin(folder)
        except (FileNotFoundError, ConnectionRefusedError):
            data = {}
        if data.get("ready") and (not quiet or not any(data[k] for k in IDLE)):
            return data
        time.sleep(0.01)
    raise TimeoutError("not ready or not idle")


IDLE = [
    "active_requests",
    "upstream_in_use",
    "upstream_waiting",
    "auth_jobs_active",
    "retired_generations",
]
KEYS = IDLE + [
    "generation",
    "target_count",
    "healthy_targets",
    "client_policies",
    "attempts_total",
    "upstream_open_connections",
    "passive_exclusions_total",
    "health_down_total",
]


def sample(folder, proc, phase):
    data = wait(folder, proc, True)
    return dict(memory=snapshot(proc.pid, phase), **{key: data[key] for key in KEYS})


def many(port, folder, proc, data):
    begin = time.monotonic_ns()
    data["empty"] = sample(folder, proc, "empty")
    with closing(
        http.client.HTTPConnection(
            "127.0.0.1", port, source_address=("127.0.0.2", 0), timeout=4
        )
    ) as conn:
        ports = set()
        statuses = []
        for i in [*range(SIZE + 1), 0, SIZE + 1]:
            item = {
                "name": "many",
                "xff": [str(ipaddress.IPv4Address("198.18.0.0") + i)],
                "host": "plain.test",
                "path": "/many",
                "peer": 2,
            }
            row = h1(port, item, None, conn)
            ports.add(row["port"])
            statuses.append(row["status"])
        data["many"] = {
            "status": statuses,
            "connections": len(ports),
            "ns": time.monotonic_ns() - begin,
        }
    data["full"] = sample(folder, proc, "full")


def controls(rendered):
    trust = 'trusted_proxies=["127.0.0.2/31"]'
    limit = 'rate_limit="race"'
    for name, key, bad in [
        ("any", trust, 'trusted_proxies=["0.0.0.0/0"]'),
        ("any6", trust, 'trusted_proxies=["::/0"]'),
        ("bad-prefix", trust, 'trusted_proxies=["127.0.0.2/33"]'),
        ("host-bits", trust, 'trusted_proxies=["127.0.0.3/31"]'),
        (
            "empty",
            trust + "\nrequire_proxy=false",
            "trusted_proxies=[]\nrequire_proxy=true",
        ),
        ("allow", ACL, "allow_cidrs=[]"),
        ("missing", limit, 'rate_limit="unknown"'),
        ("duplicate", limit, limit + "\n" + limit),
        ("unknown", limit, 'rate_limits="race"'),
        ("negative", "requests=1", "requests=-1"),
        ("period", "period_ms=60000", "period_ms=0"),
        ("burst", "burst=8", "burst=1000001"),
        ("max_clients", "max_clients=4", "max_clients=65537"),
        ("overflow", "requests=1", "requests=18446744073709551615"),
        ("edit", limit, limit + '\nrequest_headers={X-Forwarded-For="bogus"}'),
        ("alias", limit, limit + '\nrequest_headers={X_Forwarded-for="bogus"}'),
        ("matcher", limit, limit + '\nheaders={X_real_IP="bogus"}'),
        (
            "all-clients",
            rendered,
            rendered.replace("max_clients=4", "max_clients=65536"),
        ),
    ]:
        assert key in rendered
        yield name, rendered.replace(key, bad, 1)


def run_suite(folder, bin_path, backend, plain, tls, data):
    from argon2 import PasswordHasher

    secret, user = secrets.token_hex(16), secrets.token_hex(8)
    token = "Basic " + base64.b64encode(f"{user}:{secret}".encode()).decode()
    phc = PasswordHasher(memory_cost=8192, time_cost=1, parallelism=1).hash(secret)
    config = folder / "site.toml"
    config.touch(mode=0o600)
    (folder / "public/assets").mkdir(parents=True)
    (folder / "public/assets/test.css").write_bytes(b"ok")
    text = render(plain, tls, backend.server_port, user, phc)
    data["config_sha256"] = digest(text.encode())
    data["checks"] = {}
    for name, source in [*controls(text), ("valid", text)]:
        config.write_text(source)
        check = subprocess.run(
            [bin_path, "check", "-c", config],
            capture_output=True,
            timeout=3,
            check=False,
        )
        assert not any(
            v.encode() in check.stderr + check.stdout
            for v in (secret, user, token, phc)
        )
        data["checks"][name] = check.returncode
        assert (check.returncode == 0) == (name == "valid"), name
    assert not (folder / ".kubio").exists()
    cores = sorted(os.sched_getaffinity(0))[:2]
    assert len(cores) == 2
    proc = subprocess.Popen(
        ["taskset", "-c", ",".join(map(str, cores)), bin_path, "run", "-c", config],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait(folder, proc)
        data["cpus"] = sorted(os.sched_getaffinity(proc.pid))
        many(plain, folder, proc, data)
        items = list(cases())
        records = data["requests"] = []
        for item in items:
            group = item.get("group")
            if group:
                members = [v for v in items if v.get("group") == group]
                if item != members[0]:
                    continue
                if group == "h3":
                    asyncio.run(
                        h3(tls, folder / ".kubio/tls/root.pem", members, records)
                    )
                    data["cancelled"] = backend.cancelled.wait(2)
                elif group == "race":
                    barrier = threading.Barrier(32)
                    with ThreadPoolExecutor(32) as executor:
                        records.extend(
                            executor.map(
                                lambda req, barrier=barrier: h1(
                                    plain, req, token, barrier=barrier
                                ),
                                members,
                            )
                        )
                else:
                    with closing(
                        http.client.HTTPConnection(
                            "127.0.0.1",
                            plain,
                            source_address=("127.0.0.2", 0),
                            timeout=4,
                        )
                    ) as conn:
                        for req in members:
                            if req["name"] == "capacity-6":
                                data["saturated"] = sample(folder, proc, "saturated")
                                time.sleep(1.15)
                            records.append(h1(plain, req, token, conn))
                            if req["name"] == "post-denied":
                                # A rejected upload can close the H1 socket. Detect
                                # FIN before starting the next POST, never retry.
                                if (
                                    conn.sock
                                    and select.select([conn.sock], [], [], 0.15)[0]
                                ):
                                    try:
                                        assert conn.sock.recv(1, socket.MSG_PEEK) == b""
                                    except ConnectionResetError:
                                        pass
                                    conn.close()
                                data["post_closed"] = conn.sock is None
            else:
                records.append(h1(plain, item, token))
        data["quiet"] = sample(folder, proc, "quiet")
        data["metrics"] = [
            v
            for v in admin(folder, "metrics")
            if v.startswith(("kubio_rate_", "kubio_client_"))
        ]
        assert not any(v in json.dumps(data) for v in (secret, user, phc, token))
    finally:
        proc.terminate()
        try:
            data["exit"] = proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise


def run(bin_path, data):
    with (
        tempfile.TemporaryDirectory(
            dir=os.environ["KUBIO_WORK"], prefix="edge."
        ) as work,
        ThreadingHTTPServer(("127.0.0.1", 0), Origin) as backend,
    ):
        backend.receipts = data["receipts"] = []
        backend.cancelled = threading.Event()
        thread = threading.Thread(
            target=backend.serve_forever, args=(0.05,), daemon=True
        )
        thread.start()
        try:
            with (
                socket.socket() as a,
                socket.socket() as b,
                socket.socket(type=socket.SOCK_DGRAM) as udp,
            ):
                a.bind(("127.0.0.1", 0))
                b.bind(("127.0.0.1", 0))
                plain, tls = a.getsockname()[1], b.getsockname()[1]
                udp.bind(("127.0.0.1", tls))
            run_suite(Path(work), bin_path, backend, plain, tls, data)
        finally:
            backend.shutdown()
            thread.join(2)


def plan():
    import tomllib

    template = render(9876, 9877, 9878, "USER", "HASH")
    assert len(tomllib.loads(template)["site"]) == 3
    return {
        "version": 1,
        "seconds": 50,
        "setup": "Two CPUs via taskset; synthetic XFF; H3 loopback local CA; untrusted sockets 1,4 trusted 2,3 for plain site",
        "script_sha256": digest(Path(__file__).read_bytes()),
        "template_sha256": digest(template.encode()),
        "invalid": [name for name, _ in controls(template)],
        "clients": SIZE,
        "many": "1024 distinct approved from one socket then 503/429(exhausted first key)/503",
        "race": "32 connections before 60s; 8 admitted, 24 limited. Same key incl mapped. Shared path still limited",
        "inputs": [
            {
                "id": c["name"],
                "path": c["path"],
                "peer": c["peer"],
                "xff_bytes": len(",".join(c["xff"])),
                "input_sha": digest(json.dumps(c, sort_keys=True).encode()),
                "status": c["code"] or "race",
                "client": c["client"],
                "auth": int(c["path"] == "/legacy" and c["code"] == 200),
                "business": expected_backend(c),
            }
            for c in cases()
        ],
    }


def expected_backend(c):
    if c["name"] == "origin-429":
        return 1
    if c["code"] == 0:
        return "race"
    return int(c["code"] < 300 and c["path"] not in ("/admin/", "/assets/test.css"))


def quota(data, phase):
    sites = data[phase]["client_policies"]
    limits = {v["name"]: v for s in sites for v in s["limits"]}
    assert len(sites) == 3 and set(limits) == set(QUOTA) | {"direct", "cancel"}
    for key, row in limits.items():
        assert row["max_clients"] == QUOTA.get(key, (1, 4))[1]
        assert 0 <= row["entries"] <= row["max_clients"]
    return limits


def validate_receipts(calls, replies, receipts):
    count = 0
    for c, r in zip(calls, replies, strict=True):
        key = c["name"]
        assert r["id"] == key and r["source"] == c["peer"] and r["start"] < r["end"], (
            key
        )
        code = r["status"]
        if c["code"]:
            assert code == c["code"], (key, code, c["code"])
        else:
            assert code in (200, 429), key
        if key == "origin-429":
            assert r["retry"] == 360, key
        elif code == 429:
            assert 1 <= r["retry"] <= 60 and r["no_store"], key
            if c["host"] == "plain.test":
                assert r["body"] == digest(b"retry"), key
        elif code == 200 and key != "h3-2":
            assert r["body"] == digest(SSE if key == "events" else b"ok"), key
        elif code == 101:
            assert r["body"] == digest(b"frames"), key
        elif code == 404 and c["path"] != "/admin/%2f":
            assert r["body"] == digest(b"absent"), key
        taken = [x for x in receipts if x["id"] == key]
        count += len(taken)
        expected = expected_backend(c)
        matches = int(code == 200) if expected == "race" else expected
        assert len(taken) == matches * (2 if c["path"] == "/legacy" else 1), (
            key,
            len(taken),
        )
        last = r["start"]
        for i, v in enumerate(taken):
            auth = len(taken) == 2 and i == 0
            payload = body(key) if c.get("post") and not auth else b""
            assert last <= v["time_ns"] <= r["end"], key
            last = v["time_ns"]
            assert v == {
                "id": key,
                "method": "POST" if payload else "GET",
                "path": "/auth"
                if auth
                else c["path"] + ("?" + key if c["path"] == "/legacy" else ""),
                "xff_count": 1,
                "client": c["client"],
                "aliases": 0,
                "authority": True,
                "https": c.get("group") == "h3",
                "authorization": 0,
                "bytes": len(payload),
                "digest": digest(payload),
                "time_ns": last,
            }, key
    assert count == len(receipts)


def replay(d):
    assert __debug__
    assert d["plan"] == plan()
    assert d["exit"] == 0 and len(set(d["cpus"])) == 2 and d["cancelled"] is True
    assert 0 < d["seconds"] <= 50 and len(d["binary"]) == len(d["config_sha256"]) == 64
    assert set(d["checks"]) == set(plan()["invalid"]) | {"valid"}
    assert all((code == 0) == (key == "valid") for key, code in d["checks"].items())
    calls = list(cases())
    replies = d["requests"]
    validate_receipts(calls, replies, d["receipts"])

    def group(name):
        return [
            r for c, r in zip(calls, replies, strict=True) if c.get("group") == name
        ]

    assert len({r["port"] for r in group("alternate")}) == 1
    assert d["post_closed"] == (group("posts")[0]["port"] != group("posts")[1]["port"])
    h3_rows = group("h3")
    assert all(r["alpn"] == "h3" for r in h3_rows)
    assert [r["stream"] for r in h3_rows] == [0, 4, 8, 12, 16] and [
        r["cancel"] for r in h3_rows
    ] == [False, False, True, False, False]
    race = group("race")
    assert (
        len({r["port"] for r in race}) == 32
        and sum(r["status"] == 200 for r in race) == 8
    )
    window = max(r["end"] for r in race) - min(r["start"] for r in race)
    assert window < 60_000_000_000
    small = group("capacity")
    assert small[5]["end"] - small[0]["start"] < 500_000_000
    assert small[6]["start"] - small[5]["end"] > 1_000_000_000
    assert (
        d["many"]["status"] == [200] * SIZE + [503, 429, 503]
        and d["many"]["connections"] == 1
    )
    assert 0 < d["many"]["ns"] < 60_000_000_000
    for phase in ("empty", "full", "saturated", "quiet"):
        v = d[phase]
        validate(v["memory"])
        assert v["generation"] == 1 and not any(v[k] for k in IDLE)
        assert v["target_count"] == v["healthy_targets"]
        assert v["passive_exclusions_total"] == v["health_down_total"] == 0
        assert quota(d, phase)["many"]["entries"] == (0 if phase == "empty" else SIZE)
    limits = quota(d, "quiet")
    assert d["quiet"]["attempts_total"] == len(d["receipts"])
    for key, n in (
        ("invalid", 400),
        ("oversize", 431),
        ("acl_denied", 403),
        ("auth_denied", 401),
    ):
        assert sum(s[key] for s in d["quiet"]["client_policies"]) == sum(
            c["code"] == n for c in calls
        ), key
    assert sum(s["origin_429"] for s in d["quiet"]["client_policies"]) == 1
    assert sum(s["origin_503"] for s in d["quiet"]["client_policies"]) == 0
    assert quota(d, "saturated")["capacity"]["reclaimed"] == 0
    for key, expected in {
        "many": (SIZE, SIZE, 1, 2, 0),
        "capacity": (2, 6, 1, 1, 2),
        "race": (1, 8, 25, 0, 0),
        "independent": (1, 1, 0, 0, 0),
        "basic": (2, 2, 2, 0, 0),
        "legacy": (1, 1, 1, 0, 0),
        "events": (1, 1, 1, 0, 0),
        "ws": (1, 1, 1, 0, 0),
        "cancel": (1, 1, 1, 0, 0),
        "direct": (1, 1, 1, 0, 0),
    }.items():
        got = tuple(
            limits[key][k]
            for k in ("entries", "allowed", "limited", "saturated", "reclaimed")
        )
        assert got == expected, (key, got, expected)
    metrics = d["metrics"]
    for key, row in limits.items():
        for field in ("entries", "limited", "saturated", "reclaimed", "allowed"):
            label = f"kubio_rate_{field}" + ("" if field == "entries" else "_total")
            assert any(
                s.startswith(label + "{")
                and f'policy="{key}"' in s
                and s.endswith(f" {row[field]}")
                for s in metrics
            ), (key, field)
    assert not any(
        any(s in line for s in (*IP, "127.0.", "198.18.", "XFF", "/"))
        for line in metrics
    )
    return {
        "binary": d["binary"],
        "requests": len(calls),
        "receipts": len(d["receipts"]),
        "controls": len(plan()["invalid"]),
        "h3": [r["status"] for r in h3_rows],
        "post_reused": group("posts")[0]["port"] == group("posts")[1]["port"],
        "race_ms": round(window / 1e6, 3),
        "admitted": 8,
        "limited": 24,
        "reclaimed": limits["capacity"]["reclaimed"],
        "capacity": SIZE,
        "pss": [d[k]["memory"]["pss"] for k in ("empty", "full", "quiet")],
        "anonymous": [d[k]["memory"]["anon"] for k in ("empty", "full", "quiet")],
        "fd": d["quiet"]["memory"]["fd"],
        "seconds": d["seconds"],
    }


def verify(root):
    from copy import deepcopy

    data = json.loads((Path(root) / "edge.json").read_text())
    result = replay(data)

    def bad_limit(d):
        quota(d, "quiet")["race"]["allowed"] += 1

    probes = [
        lambda d: d["receipts"].pop(),
        lambda d: d["receipts"].append(d["receipts"][0]),
        lambda d: d["receipts"][0].update(client="C"),
        lambda d: d["requests"][0].update(status=429),
        lambda d: d["quiet"].update(generation=2),
        lambda d: d["quiet"].update(healthy_targets=0),
        bad_limit,
    ]
    for edit in probes:
        altered = deepcopy(data)
        edit(altered)
        try:
            replay(altered)
        except AssertionError:
            continue
        raise ValueError("accepted altered edge ledger")
    result["mutations"] = len(probes)
    return result


def markdown(s):
    return f"""### 주소·경로·한도 경계

- 합성 XFF와 직접 연결 {s["requests"]}건을 원점·인증 영수증 {s["receipts"]}건과 대조했다. 무효 설정 {s["controls"]}건을 거절했다. HTTP/1.1 한 연결에서 A, B, 거절, A를 확인했다.
- HTTP/3 상태는 {s["h3"]}다. 세 번째 스트림의 응답을 취소한 후 같은 주소의 한도 소진과 다른 주소의 승인을 확인했다. SSE와 WebSocket은 프레임이 늘어도 개시 한 번만 계산했다.
- 2코어에서 포트가 다른 32개 연결과 매핑 주소를 섞었다. {s["race_ms"]}ms 동안 {s["admitted"]}건 승인, {s["limited"]}건 제한이었다. 작은 표는 완전히 충전된 키 {s["reclaimed"]}개를 회수했다.
- {s["capacity"]}개 주소를 넣기 전, 채운 직후, 전체 시험 후 정지점의 PSS는 {s["pss"]} KiB, 익명 PSS는 {s["anonymous"]} KiB였다. 메모리는 프로세스 전체이며 마지막 FD는 {s["fd"]}개였다. [원본](results/m37/edge.json)
"""


def main():
    p = argparse.ArgumentParser()
    p.add_argument("out", type=Path)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    assert __debug__
    planned = plan()
    if args.dry_run:
        print(json.dumps(planned, indent=2))
        return
    if args.out.exists():
        raise FileExistsError(args.out)
    start = time.monotonic()
    binary = Path(os.environ["KUBIO"]).resolve()
    d = {"plan": planned, "binary": digest(binary.read_bytes())}
    try:
        run(binary, d)
    finally:
        d["seconds"] = round(time.monotonic() - start, 4)
        with args.out.open("x") as f:
            json.dump(d, f, indent=1)
            f.write("\n")
    print(json.dumps(replay(d)))


if __name__ == "__main__":
    main()
