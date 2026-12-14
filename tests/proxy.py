"""M3 integration test. KUBIO must name the executable under test."""
import contextlib
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
KUBIO = Path(os.environ["KUBIO"]).resolve()
HERE = "127.0.0.1"
CHUNK = b"0123456789abcdef" * 2048
SIZE = 32 << 20


def port(value=0):
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((HERE, value))
        return sock.getsockname()[1]


def isolate_if_busy():
    # Keep the exact addresses in examples/local.toml. Never probe a service
    # already listening on a fixed example port.
    try:
        for number in (8080, 9001, 9002):
            port(number)
    except OSError:
        if os.getenv("KUBIO_NETNS") or not shutil.which("bwrap"):
            raise RuntimeError("example ports busy, run inside an isolated network namespace")
        os.environ["KUBIO_NETNS"] = "1"
        os.execvp("bwrap", ["bwrap", "--unshare-net", "--bind", "/", "/",
                           "--dev-bind", "/dev", "/dev", "--proc", "/proc", "--",
                           sys.executable, *sys.argv])


def wait_until(predicate, seconds=3):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.04)
    raise AssertionError(f"condition not met in {seconds}s")


@contextlib.contextmanager
def run(cfg, listen):
    process = subprocess.Popen([KUBIO, "run", "-c", cfg])

    def started():
        assert process.poll() is None, f"kubio exited with {process.returncode}"
        try:
            with socket.create_connection((HERE, listen), 0.2):
                return True
        except OSError:
            return False

    try:
        wait_until(started)
        yield process
    finally:
        process.terminate()
        try:
            assert process.wait(timeout=5) == 0
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise


def request(listen, path, method="GET", body=None, headers=None):
    with contextlib.closing(http.client.HTTPConnection(HERE, listen, timeout=4)) as client:
        client.request(method, path, body, {"Host": "localhost", **(headers or {})})
        response = client.getresponse()
        return response.status, response.read(), response.headers


class Backend(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def headers_for(self, length):
        self.send_response(200)
        self.send_header("Content-Length", str(length))
        self.send_header("Connection", "close, Unwanted" if self.server.fixed else "Unwanted")
        self.send_header("Unwanted", "must not pass")
        self.send_header("X-Backend-Port", str(self.client_address[1]))
        self.end_headers()
        self.close_connection = self.server.fixed

    def send_bytes(self, data):
        self.headers_for(len(data))
        self.wfile.write(data)

    def do_POST(self):
        if self.path == "/trailers":
            self.connection.settimeout(3)
            assert self.headers["TE"] == "trailers"
            assert self.headers["Transfer-Encoding"] == "chunked"
            assert self.rfile.readline() == b"2\r\n"
            assert self.rfile.read(4) == b"ok\r\n"
            assert self.rfile.readline() == b"0\r\n"
            assert http.client.parse_headers(self.rfile)["X-End"] == "one"
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Trailer", "X-End")
            self.end_headers()
            self.wfile.write(b"2\r\nok\r\n0\r\nX-End: two\r\n\r\n")
            return
        self.server.posts += 1
        remaining = int(self.headers["Content-Length"])
        digest = hashlib.sha256()
        while remaining:
            block = self.rfile.read(min(remaining, len(CHUNK)))
            if not block:
                return
            remaining -= len(block)
            digest.update(block)
            if self.path == "/upload":
                time.sleep(0.0005)
        if self.path == "/post":
            self.close_connection = True
            return
        self.send_bytes(digest.hexdigest().encode())

    def do_GET(self):
        if self.path == "/healthz":
            self.send_bytes(b"ok")
        elif self.path == "/forward":
            data = {k.lower(): v for k, v in self.headers.items()}
            self.send_bytes(json.dumps(data).encode())
        elif self.path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"data: first\n\n")
            self.server.resume.wait(3)
            self.wfile.write(b"data: final\n\n")
        elif self.path in ("/retry", "/no-retry") and self.server.name == "a":
            self.close_connection = True
        elif self.path == "/slow":
            self.close_connection = True
            time.sleep(0.8)
        elif self.path == "/stall":
            self.headers_for(2)
            self.wfile.write(b"a")
            self.close_connection = True
            time.sleep(0.8)
        elif self.path in ("/download", "/abort"):
            self.headers_for(SIZE)
            try:
                for _ in range(SIZE // len(CHUNK)):
                    self.wfile.write(CHUNK)
                    if self.path == "/abort":
                        time.sleep(0.01)
            except OSError:
                self.close_connection = True
                self.server.aborted.set()
        elif self.path == "/ws":
            self.close_connection = True
            assert self.headers["Upgrade"].lower() == "websocket"
            self.send_response(101)
            self.send_header("Connection", "Upgrade")
            self.send_header("Upgrade", "websocket")
            self.send_header("Sec-WebSocket-Accept", "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")
            self.end_headers()
            self.connection.settimeout(3)
            # A masked 2-byte text frame "hi" with mask 01 02 03 04.
            while self.rfile.read(8) == b"\x81\x82\x01\x02\x03\x04ik":
                self.wfile.write(b"\x81\x02hi")
        else:
            self.send_bytes(self.server.name.encode())


@contextlib.contextmanager
def backend(name, listen=0):
    with http.server.ThreadingHTTPServer((HERE, listen), Backend) as server:
        server.name, server.fixed, server.posts = name, bool(listen), 0
        server.resume, server.aborted = threading.Event(), threading.Event()
        thread = threading.Thread(target=server.serve_forever, args=(0.04,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=2)


def exact_b(tmp):
    shutil.copytree(ROOT / "examples" / "public", tmp / "public")
    cfg = tmp / "local.toml"
    shutil.copyfile(ROOT / "examples" / "local.toml", cfg)

    def get():
        return request(8080, "/api")[0:2]

    with contextlib.ExitStack() as stack:
        a = contextlib.ExitStack()
        b = contextlib.ExitStack()
        stack.enter_context(a)
        stack.enter_context(b)
        a.enter_context(backend("a", 9001))
        b.enter_context(backend("b", 9002))
        stack.enter_context(run(cfg, 8080))
        assert request(8080, "/healthz")[:2] == (200, b"ok")
        assert request(8080, "/")[:2] == (200, (tmp / "public/index.html").read_bytes())
        assert [get() for _ in range(4)] == [(200, b"a"), (200, b"b")] * 2
        b.close()
        # First failed connection triggers passive exclusion before the next probe.
        assert get() == (200, b"a")
        assert get()[0] in (200, 502)
        assert all(get() == (200, b"a") for _ in range(6))
        restored = stack.enter_context(contextlib.ExitStack())
        restored.enter_context(backend("b", 9002))
        wait_until(lambda: get() == (200, b"b"), 7)
        assert get() == (200, b"a")
        assert get() == (200, b"b")
        # Stop both servers without disturbing the front-end.
        a.close()
        restored.close()
        start = time.monotonic()
        failures = [get()[0] for _ in range(4)]
        assert failures[-1] == 503 and all(s in (502, 503) for s in failures), failures
        assert time.monotonic() - start < 1.5
        assert request(8080, "/healthz")[:2] == (200, b"ok")
        print("M3 exact B: rotation, failure, active recovery and all-down", failures)


def trailers(listen):
    with socket.create_connection((HERE, listen), 3) as client:
        client.sendall(b"POST /trailers HTTP/1.1\r\nHost: localhost\r\n"
                       b"Connection: TE, close\r\nTE: trailers\r\n"
                       b"Transfer-Encoding: chunked\r\nTrailer: X-End\r\n\r\n"
                       b"2\r\nok\r\n0\r\nX-End: one\r\n\r\n")
        with client.makefile("rb") as stream:
            assert stream.readline().startswith(b"HTTP/1.1 200 ")
            assert http.client.parse_headers(stream)["Trailer"].lower() == "x-end"
            assert stream.readline() == b"2\r\n"
            assert stream.read(4) == b"ok\r\n"
            assert stream.readline() == b"0\r\n"
            assert http.client.parse_headers(stream)["X-End"] == "two"


def websocket(listen, cfg):
    with socket.create_connection((HERE, listen), 3) as client:
        client.sendall(b"GET /ws HTTP/1.1\r\nHost: localhost\r\n"
                       b"Connection: keep-alive, Upgrade\r\nUpgrade: websocket\r\n"
                       b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                       b"Sec-WebSocket-Version: 13\r\n\r\n")
        with client.makefile("rb") as stream:
            status = stream.readline()
            assert status.startswith(b"HTTP/1.1 101 "), status
            headers = http.client.parse_headers(stream)
            assert headers["Sec-WebSocket-Accept"] == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
            client.sendall(b"\x81\x82\x01\x02\x03\x04ik")
            assert stream.read(4) == b"\x81\x02hi"
            start = time.monotonic()
            subprocess.run([KUBIO, "reload", "-c", cfg], check=True, timeout=3)
            # An accepted tunnel remains usable during its old generation's grace period.
            client.sendall(b"\x81\x82\x01\x02\x03\x04ik")
            assert stream.read(4) == b"\x81\x02hi"
            assert stream.read(1) == b""
            assert 0.75 <= time.monotonic() - start < 2.5


def memory(pid):
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1])
    raise AssertionError("VmRSS unavailable")


def transfers(process, listen):
    digest = hashlib.sha256()
    baseline = peak = memory(process.pid)
    with contextlib.closing(http.client.HTTPConnection(HERE, listen, timeout=4)) as client:
        client.putrequest("POST", "/upload", skip_host=True)
        client.putheader("Host", "localhost")
        client.putheader("Content-Length", str(SIZE))
        client.endheaders()
        for i in range(SIZE // len(CHUNK)):
            client.send(CHUNK)
            digest.update(CHUNK)
            if i % 16 == 0:
                peak = max(peak, memory(process.pid))
        response = client.getresponse()
        assert response.status == 200 and response.read() == digest.hexdigest().encode()
        client.request("GET", "/download", headers={"Host": "localhost"})
        response = client.getresponse()
        assert response.status == 200
        for i in range(SIZE // len(CHUNK)):
            assert response.read(len(CHUNK)) == CHUNK
            time.sleep(0.0005)
            if i % 16 == 0:
                peak = max(peak, memory(process.pid))
        assert response.read() == b""
    assert peak - baseline < SIZE // 2048, (baseline, peak)
    print(f"M3 {SIZE >> 20} MiB upload + slow download: sampled RSS {baseline} → {peak} KiB")


def streaming(tmp, a, b):
    listen = port()
    origin = f"http://{HERE}:{a.server_port}"
    backup = f"http://{HERE}:{b.server_port}"
    cfg = tmp / "stream.toml"
    blocks = [f'[server]\nhttp_listen = "{HERE}:{listen}"\n[server.limits]\ngrace_s = 1']
    routes = []
    for name, options in [
        ("retry", "retries = 1"),
        ("no-retry", ""),
        ("post", "retries = 2"),
        ("slow", "header_timeout_ms = 150"),
        ("stall", "idle_timeout_ms = 150"),
        ("main", "max_in_flight = 1"),
    ]:
        targets = [origin, backup] if name in ("retry", "no-retry", "post") else [origin]
        blocks.append(f'[upstream.{name}]\ntargets = {json.dumps(targets)}\n{options}')
        route = "" if name == "main" else f'path = "/{name}"\n'
        routes.append(f'[[site.route]]\n{route}upstream = "{name}"')
    blocks.append('[[site]]\nhost = "localhost"\ntls = "off"')
    cfg.write_text("\n".join(blocks + routes))
    with run(cfg, listen) as process:
        code, body, headers = request(listen, "/forward", headers={
            "Connection": "Keep-Alive, Unwanted", "Unwanted": "remove",
            "Forwarded": "for=spoofed", "X-Forwarded-For": "spoofed", "X-Real-IP": "spoofed",
        })
        assert code == 200 and "Unwanted" not in headers
        forwarded = json.loads(body)
        assert not {"forwarded", "unwanted", "connection", "x-real-ip"} & forwarded.keys()
        assert forwarded["x-forwarded-for"] == HERE
        assert forwarded["x-forwarded-proto"] == "http"
        assert forwarded["x-forwarded-host"] == "localhost"
        assert headers["X-Backend-Port"] == request(listen, "/")[2]["X-Backend-Port"]
        assert request(listen, "/retry")[:2] == (200, b"b")
        assert request(listen, "/no-retry")[0] == 502
        assert request(listen, "/post", "POST", b"once")[0] == 502
        assert (a.posts, b.posts) == (1, 0)
        start = time.monotonic()
        assert request(listen, "/slow")[0] == 504 and time.monotonic() - start < 0.65
        start = time.monotonic()
        try:
            request(listen, "/stall")
            raise AssertionError("stalled body should be cut short")
        except http.client.IncompleteRead:
            assert time.monotonic() - start < 0.65
        with contextlib.closing(http.client.HTTPConnection(HERE, listen, timeout=3)) as client:
            start = time.monotonic()
            client.request("GET", "/events", headers={"Host": "localhost"})
            response = client.getresponse()
            assert response.readline() == b"data: first\n"
            first = time.monotonic() - start
            assert first < 0.8
            assert request(listen, "/")[0] == 503
            a.resume.set()
            assert response.read() == b"\ndata: final\n\n"
        assert request(listen, "/")[0] == 200
        trailers(listen)
        transfers(process, listen)
        with contextlib.closing(http.client.HTTPConnection(HERE, listen, timeout=3)) as client:
            client.request("GET", "/abort", headers={"Host": "localhost"})
            with client.getresponse() as response:
                assert response.read(32) == CHUNK[:32]
        assert a.aborted.wait(2), "upstream did not observe cancellation"
        websocket(listen, cfg)
        assert request(listen, "/")[0] == 200
        print(f"M3 headers, pooling, retry guard (POST count 1), timeouts, SSE {first*1000:.2f} ms,"
              " saturation recovery, cancellation and WebSocket OK")


if __name__ == "__main__":
    isolate_if_busy()
    with tempfile.TemporaryDirectory(prefix="kubio-proxy-") as folder:
        exact_b(Path(folder))
        with backend("a") as first, backend("b") as second:
            streaming(Path(folder), first, second)
