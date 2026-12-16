"""Synthetic upstream peers. Only request numbers and equality evidence leave RAM."""

import http.server
import socket
import threading
import time

from orders import GROUP, PATH, PRIVATE, USER, Peers

HOST = "orders.test"
OTHER = "other.test"
INDEX = b"<!doctype html><title>Orders</title>\n" + b" " * (1024 - 37)
POST = {"post", "refused_post", "offline", "uncertain"}


def revision(values):
    return values[0] if values in (["v1"], ["v2"]) else None


class Shop(Peers):
    """M32 token, pair of identities and origin lifetime. No upstream networking."""

    def __init__(self):
        super().__init__(HOST)
        self.intents = {}
        self.lock = threading.Lock()
        self.data["sockets"] = []
        self.live = {n: 0 for n in ("A", "B", "auth")}

    def connections(self):
        with self.lock:
            return dict(self.live)

    def handler(self, origin):
        lab = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def track(self, delta):
                with lab.lock:
                    lab.live[origin] += delta
                    lab.data["sockets"].append(
                        {"us": lab.now(), "origin": origin, "delta": delta}
                    )

            def setup(self):
                super().setup()
                self.track(1)

            def finish(self):
                try:
                    super().finish()
                finally:
                    self.track(-1)

            def log_message(self, *_):
                pass

            def reply(self, code, data=b"", fields=()):
                self.send_response(code)
                if code != 204:
                    self.send_header("Content-Length", str(len(data)))
                for k, v in fields:
                    self.send_header(k, v)
                self.end_headers()
                if data:
                    self.wfile.write(data)

            def do_GET(self):
                cpu = time.thread_time_ns()
                start = lab.now()
                h = self.headers
                body = self.rfile.read(min(1024, int(h.get("Content-Length", "0"))))
                empty = not body and "Transfer-Encoding" not in h
                if origin == "auth":
                    i = lab.by_cookie.get(h.get("Cookie"), -1)
                    kind = lab.intents[i]
                    valid = (
                        empty
                        and self.command == "GET"
                        and h.get_all("Host") == [HOST]
                        and self.path == "/verify?view=full"
                        and h.get_all("X-Forwarded-Uri") == [PATH]
                        and h.get_all("X-Forwarded-Method")
                        == ["POST" if kind in POST else "GET"]
                        and len(h.get_all("Cookie", [])) == 1
                        and h.get_all("Authorization")
                        == ["Bearer " + lab.tokens[i % 2]]
                        and not any(k in h for k in (USER, GROUP, "X-Order"))
                    )
                    code = 204 if valid and not lab.expected[i][1] else 403
                    if kind == "offline":
                        code = 503
                    row = {
                        "id": i,
                        "us": start,
                        "valid": valid,
                        "user": i % 2,
                        "status": code,
                    }
                    lab.data["auth"].append(row)
                    identity = (
                        ("Remote-User", lab.users[i % 2]),
                        ("Remote-Groups", lab.groups[i % 2]),
                    )
                    self.reply(code, fields=identity if code == 204 else ())
                elif self.path == "/ready":
                    row = {
                        "target": origin,
                        "us": start,
                        "status": 200,
                        "valid": empty
                        and self.command == "GET"
                        and not any(k in h for k in (*PRIVATE, USER, GROUP, "X-Order")),
                    }
                    lab.data["probes"].append(row)
                    self.reply(200)
                else:
                    i = int(h.get("X-Order", "-1"))
                    code, _, _, _ = lab.expected[i]
                    kind = lab.intents[i]
                    if origin == "B":
                        code = 200
                    sent = f"{lab.payload}:{i}".encode() if kind in POST else b""
                    row = {
                        "id": i,
                        "us": start,
                        "target": origin,
                        "method": self.command,
                        "user": i % 2,
                        "revision": revision(h.get_all("X-Revision")),
                        "status": None if kind == "uncertain" else code,
                        "identity": h.get_all(USER) == [lab.users[i % 2]]
                        and h.get_all(GROUP) == [lab.groups[i % 2]],
                        "clean": not any(k in h for k in PRIVATE),
                        "uri": self.path == "/internal/orders?view=full"
                        and h.get_all("Host") == [HOST],
                        "bytes": len(body),
                        "body": body == sent,
                    }
                    lab.data["orders"].append(row)
                    row["headers"] = lab.now()
                    if kind == "uncertain":
                        self.connection.shutdown(socket.SHUT_WR)
                        self.close_connection = True
                    elif kind == "sse":
                        self.send_response(code)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(b"data: start\n\n")
                        if not lab.stream_release.wait(25):
                            raise TimeoutError("SSE gate")
                        row["release"] = lab.now()
                        self.wfile.write(b"data: end\n\n")
                        self.close_connection = True
                    else:
                        self.reply(code, origin.encode(), [("X-Peer", origin)])
                row.update(cpu_ns=time.thread_time_ns() - cpu, end=lab.now())

            do_POST = do_GET

        return Handler
