"""Local M28 test peers. Never persist a header value, payload, or server traceback."""

import contextlib
import http.server
import secrets
import socketserver
import ssl
import threading
import time

import h2.config
import h2.connection
import h2.events
from m22_streams import ACCEPT, receive, rpc_blob
from m27_reference import HOST, IP, require

USER = "x-authenticated-user"
GROUP = "x-authenticated-groups"
ID_FIELDS = {USER, GROUP, "remote-user", "remote-groups"}
PRIVATE = {"authorization", "cookie", "set-cookie"}
BIG = b"abcdefghijklmnop" * 65536
TRAILER = ("x-test-trailer", "retained")


def reserved(key):
    return key.lower().replace("_", "-") in ID_FIELDS


def unsafe(fields):
    return sum(reserved(k) or k.lower() in PRIVATE for k, _ in fields)


@contextlib.contextmanager
def listen(server):
    server.server_activate()
    server.errors = 0

    def error(*args):
        server.errors += 1

    server.handle_error = error
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield
    finally:
        server.shutdown()
        thread.join(1)
        require(server.errors == 0, "peer handler error")


class Peers:
    def __init__(self, row, cases):
        self.row = row
        row.update(auth=[], business=[], tls_refused=0)
        self.cases = cases
        self.tokens = {name: secrets.token_hex(16) for name in cases}
        self.user, self.group, self.forge = (secrets.token_hex(16) for _ in range(3))
        self.private = [*self.tokens.values(), self.user, self.group, self.forge]
        self.start = time.monotonic_ns()
        self.ids = {self.path(k): k for k in cases}
        self.started = {k: threading.Event() for k in cases}
        self.closed = {k: threading.Event() for k in cases}
        self.prefix = threading.Event()
        self.release = threading.Event()

    def stamp(self):
        return (time.monotonic_ns() - self.start) // 1000

    def path(self, key):
        return ("/rpc/" if key.startswith("grpc") else "/job/") + str(
            self.cases[key]["id"]
        )

    def client_fields(self, key):
        value = self.tokens[key]
        return [
            ("cookie", "session=" + value),
            ("authorization", "Bearer " + value),
            ("x-case", str(self.cases[key]["id"])),
            ("remote_user", self.forge),
            (GROUP, self.forge),
        ]

    def record_origin(self, path, method, fields):
        key = self.ids[path]
        ident = [(k.lower(), v) for k, v in fields if reserved(k)]
        record = {
            "id": self.cases[key]["id"],
            "at_us": self.stamp(),
            "method": method,
            "linked": [v for k, v in fields if k.lower() == "x-case"]
            == [str(self.cases[key]["id"])],
            "identity_ok": sorted(ident) == [(GROUP, self.group), (USER, self.user)],
            "credential_count": sum(k.lower() in PRIVATE for k, _ in fields),
        }
        self.row["business"].append(record)
        return key, record

    def auth(self):
        peers = self

        class Authorization(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_GET(self):
                self.connection.settimeout(4)
                key = peers.ids[self.headers["x-forwarded-uri"]]
                row = {
                    "id": peers.cases[key]["id"],
                    "at_us": peers.stamp(),
                    "port": self.client_address[1],
                    "method": self.headers["x-forwarded-method"],
                    "credentials_ok": all(
                        self.headers.get_all(k) == [v]
                        for k, v in peers.client_fields(key)[:2]
                    ),
                    "forged_count": sum(
                        reserved(k) or k.lower() == "x-case" for k in self.headers
                    ),
                    "verify_ok": self.path == "/verify"
                    and self.headers["host"] == HOST,
                    "empty": self.headers.get("Content-Length", "0") == "0"
                    and "Transfer-Encoding" not in self.headers,
                }
                peers.row["auth"].append(row)
                peers.started[key].set()
                if key in ("interrupted", "invalid-head"):
                    self.close_connection = True
                    if key == "invalid-head":
                        self.wfile.write(b"invalid\r\n\r\n")
                    return
                if key in ("hold-first", "hold-second"):
                    require(peers.release.wait(3), "admission gate")
                if key in ("timeout", "cancel-before", "shutdown"):
                    self.await_close(key, row)
                    return
                payload = b"x" * {
                    "limit": 65536,
                    "limit-plus": 65537,
                    "partial": 1,
                    "slow-body": 1,
                }.get(key, 0)
                row.update(sent_us=peers.stamp(), offered=len(payload))
                self.send_response(200)
                self.send_header("Remote-User", peers.user)
                self.send_header("Remote-Groups", peers.group)
                self.send_header("Set-Cookie", peers.forge)
                self.send_header(
                    "Content-Length",
                    str(2 if key in ("partial", "slow-body") else len(payload)),
                )
                self.end_headers()
                if payload:
                    try:
                        self.wfile.write(payload)
                    except (BrokenPipeError, ConnectionResetError):
                        require(key == "limit-plus", "body delivery")
                if key == "partial":
                    self.close_connection = True
                if key == "slow-body":
                    self.await_close(key, row)

            def await_close(self, key, row):
                self.close_connection = True
                try:
                    require(
                        not self.rfile.read(1), "auth connection reused while pending"
                    )
                except ConnectionResetError:
                    pass
                row["closed_us"] = peers.stamp()
                peers.closed[key].set()

        # Reserve the port before listen() so the refusal and recovery use one URL.
        server = http.server.ThreadingHTTPServer(
            (IP, 0), Authorization, bind_and_activate=False
        )
        server.server_bind()
        return server

    def origin(self):
        peers = self

        class Business(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_GET(self):
                self.connection.settimeout(3)
                key, row = peers.record_origin(
                    self.path, self.command, list(self.headers.items())
                )
                self.close_connection = True
                if key.startswith("ws"):
                    self.send_response(101)
                    self.send_header("Connection", "Upgrade")
                    self.send_header("Upgrade", "websocket")
                    self.send_header("Sec-WebSocket-Accept", ACCEPT)
                    self.send_header("Remote-User", peers.forge)
                    self.send_header(GROUP, peers.forge)
                    self.end_headers()
                    row["frames"] = 0
                    while True:
                        try:
                            result = receive(self.rfile)
                        except ConnectionResetError:
                            result = None
                        if result is None:
                            row["closed_us"] = peers.stamp()
                            peers.closed[key].set()
                            return
                        opcode, data = result
                        if opcode == 0x88:
                            self.wfile.write(b"\x88\x02\x03\xe8")
                            return
                        require(opcode == 0x81 and data == b"ping", "WS frame")
                        row["frames"] += 1
                        self.wfile.write(b"\x81\x04pong")
                if key == "large":
                    require(self.rfile.read(1) == BIG[:1], "first byte")
                    row["prefix_us"] = peers.stamp()
                    peers.prefix.set()
                    row["body_ok"] = self.rfile.read(len(BIG) - 1) == BIG[1:]
                self.send_response(200)
                self.send_header("Connection", "close")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"OK")

            do_POST = do_GET

        return http.server.ThreadingHTTPServer(
            (IP, 0), Business, bind_and_activate=False
        )

    def untrusted(self, root):
        peers = self
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(root / "leaf.pem", root / "leaf.key")

        class Untrusted(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(3)
                try:
                    with context.wrap_socket(self.request, server_side=True):
                        raise ValueError("untrusted handshake accepted")
                except ssl.SSLError:
                    peers.row["tls_refused"] += 1

        return socketserver.ThreadingTCPServer(
            (IP, 0), Untrusted, bind_and_activate=False
        )

    def rpc(self):
        peers = self

        class Echo(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(8)
                conn = h2.connection.H2Connection(
                    h2.config.H2Configuration(
                        client_side=False, header_encoding="ascii"
                    )
                )
                conn.initiate_connection()
                self.request.sendall(conn.data_to_send())
                streams = {}
                while data := self.request.recv(65536):
                    for e in conn.receive_data(data):
                        stream = getattr(e, "stream_id", None)
                        if isinstance(e, h2.events.RequestReceived):
                            h = dict(e.headers)
                            key, r = peers.record_origin(
                                h[":path"], h[":method"], e.headers
                            )
                            require(h["content-type"] == "application/grpc", "RPC type")
                            r["frames"] = 0
                            streams[stream] = (key, r, bytearray())
                            conn.send_headers(
                                stream,
                                [
                                    (":status", "200"),
                                    ("content-type", "application/grpc"),
                                    (GROUP, peers.forge),
                                ],
                            )
                        elif isinstance(e, h2.events.DataReceived):
                            key, r, buf = streams[stream]
                            buf.extend(e.data)
                            conn.acknowledge_received_data(
                                e.flow_controlled_length, stream
                            )
                            while len(buf) >= len(rpc_blob(b"ping")):
                                require(buf[:9] == rpc_blob(b"ping"), "RPC message")
                                del buf[:9]
                                r["frames"] += 1
                                conn.send_data(stream, rpc_blob(b"pong"))
                        elif isinstance(e, h2.events.TrailersReceived):
                            _, r, _ = streams[stream]
                            r.update(
                                upload_private=unsafe(e.headers),
                                upload_marker=TRAILER in e.headers,
                            )
                        elif isinstance(e, h2.events.StreamEnded):
                            conn.send_headers(
                                stream,
                                [("grpc-status", "0"), TRAILER, *peers.bad_trailers()],
                                end_stream=True,
                            )
                        elif isinstance(e, h2.events.StreamReset):
                            key, r, _ = streams[stream]
                            r["reset_us"] = peers.stamp()
                            peers.closed[key].set()
                        elif isinstance(e, h2.events.ConnectionTerminated):
                            return
                    self.request.sendall(conn.data_to_send())

        return socketserver.ThreadingTCPServer((IP, 0), Echo, bind_and_activate=False)

    def bad_trailers(self):
        return [
            (k, self.forge)
            for k in sorted(
                ID_FIELDS | PRIVATE | {"x_authenticated_groups", "remote_user"}
            )
        ]
