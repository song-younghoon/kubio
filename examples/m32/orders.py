"""Loopback session validator and P17 order peers. Retain only synthetic indices."""

import contextlib
import http.server
import secrets
import threading
import time

IP = "127.0.0.1"
PATH = "/api/orders?view=full"
USER = "X-Authenticated-User"
GROUP = "X-Authenticated-Groups"
PRIVATE = ("Authorization", "Cookie", "Remote-User", "Remote-Groups")


class Peers:
    """One cookie per operation, two identities, two individually recorded backends."""

    def __init__(self, host):
        self.host = host
        self.start = time.monotonic_ns()
        self.users, self.groups, self.tokens = (
            [secrets.token_hex(16) for _ in range(2)] for _ in range(3)
        )
        self.payload = secrets.token_hex(16)
        self.by_cookie = {}
        self.expected = {}
        self.stream_release = threading.Event()
        self.data = {"auth": [], "orders": [], "probes": []}
        self.ports = {}

    def now(self):
        return (time.monotonic_ns() - self.start) // 1000

    def issue(self, i, status=200, deny=False, stream=False):
        if i in self.expected:
            raise ValueError("duplicate operation id")
        cookie = "s=" + secrets.token_hex(16)
        self.by_cookie[cookie] = i
        body = b"" if stream else f"{self.payload}:{i}".encode()
        self.expected[i] = (status, deny, stream, body)
        return {
            "X-Order": str(i),
            "Authorization": "Bearer " + self.tokens[i % 2],
            "Cookie": cookie,
            USER: self.users[1 - i % 2],
        }, body

    def secret_hits(self, blob):
        values = self.users + self.groups + self.tokens + [self.payload]
        return sum(v.encode() in blob for v in values + [v[2:] for v in self.by_cookie])

    def handler(self, origin):
        lab = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, *_):
                pass

            def reply(self, status, data=b"", headers=()):
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                if status != 204:
                    self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if data:
                    self.wfile.write(data)

            def do_GET(self):
                t = lab.now()
                h = self.headers
                body = self.rfile.read(min(1024, int(h.get("Content-Length", "0"))))
                empty = not body and "Transfer-Encoding" not in h
                if origin == "auth":
                    i = lab.by_cookie.get(h.get("Cookie"), -1)
                    _, deny, stream, _ = lab.expected[i]
                    valid = (
                        self.command == "GET"
                        and empty
                        and len(h.get_all("Cookie", [])) == 1
                        and h.get_all("Authorization")
                        == ["Bearer " + lab.tokens[i % 2]]
                        and h.get_all("Host") == [lab.host]
                        and USER not in h
                        and GROUP not in h
                    )
                    code = 204 if valid and not deny else 403
                    lab.data["auth"].append(
                        {
                            "id": i,
                            "us": t,
                            "status": code,
                            "user": i % 2,
                            "uri": self.path == "/verify?view=full",
                            "forwarded": h.get_all("X-Forwarded-Uri") == [PATH]
                            and h.get_all("X-Forwarded-Method")
                            == ["GET" if stream else "POST"],
                            "valid": valid,
                        }
                    )
                    response = (
                        ("Remote-User", lab.users[i % 2]),
                        ("Remote-Groups", lab.groups[i % 2]),
                    )
                    self.reply(code, headers=response if code == 204 else ())
                elif self.path == "/ready":
                    lab.data["probes"].append(
                        {
                            "target": origin,
                            "us": t,
                            "status": 200,
                            "valid": empty
                            and self.command == "GET"
                            and not any(
                                k in h for k in (*PRIVATE, USER, GROUP, "X-Order")
                            ),
                        }
                    )
                    self.reply(200)
                else:
                    i = int(h.get("X-Order", "-1"))
                    code, _, stream, sent = lab.expected[i]
                    row = {
                        "id": i,
                        "us": t,
                        "status": code,
                        "target": origin,
                        "user": i % 2,
                        "method": self.command,
                        "uri": self.path == "/internal/orders?view=full"
                        and h.get_all("Host") == [lab.host],
                        "identity": h.get_all(USER) == [lab.users[i % 2]]
                        and h.get_all(GROUP) == [lab.groups[i % 2]],
                        "body": sent == body,
                        "private": any(k in h for k in PRIVATE),
                    }
                    lab.data["orders"].append(row)
                    row["headers"] = lab.now()
                    if stream:
                        self.send_response(code)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(b"data: start\n\n")
                        if not lab.stream_release.wait(20):
                            raise TimeoutError("stream gate")
                        row["release"] = lab.now()
                        self.wfile.write(b"data: end\n\n")
                        self.close_connection = True
                    else:
                        self.reply(code, origin.encode())

            do_POST = do_GET

        return Handler

    def __enter__(self):
        class Server(http.server.ThreadingHTTPServer):
            def handle_error(self, *_):
                errors.append(True)

        self.errors = errors = []
        with contextlib.ExitStack() as cleanup:
            for name in ("auth", "A", "B"):
                srv = cleanup.enter_context(Server((IP, 0), self.handler(name)))
                self.ports[name] = srv.server_port
                threading.Thread(
                    target=srv.serve_forever, args=(0.01,), daemon=True
                ).start()
                cleanup.callback(srv.shutdown)
            self.cleanup = cleanup.pop_all()
        return self

    def __exit__(self, typ, *_):
        self.stream_release.set()
        self.cleanup.close()
        if typ is None and self.errors:
            raise RuntimeError("order peer failed")
