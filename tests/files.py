"""Exercise static and proxied representations using the real kubio binary."""
import gzip
import http.client
import http.server
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time

try:
    from compression import zstd
except ImportError:
    zstd = None

BINARY = Path(os.environ.get("KUBIO", "target/debug/kubio")).resolve()
DATA = b"0123456789abcdefghijklmnopqrstuv" * 8193
GZIP = gzip.compress(DATA, mtime=12345678)


def zstd_convert(content, compress=False):
    if zstd:
        return zstd.compress(content) if compress else zstd.decompress(content)
    flag = "-qc" if compress else "-qdc"
    return subprocess.check_output(["zstd", flag], input=content, timeout=5)


class Upstream(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        payload = GZIP if self.path == "/encoded" else DATA
        self.send_response(200)
        if self.path == "/encoded":
            self.send_header("Content-Encoding", "gzip")
        if self.path == "/passthrough":
            self.send_header("Cache-Control", "private, no-transform")
        mime = "text/event-stream" if self.path == "/events" else "text/plain"
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("ETag", '"upstream"')
        self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(payload)


def exercise(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)

    def get(path, status=200, *, method="GET", host="localhost", **headers):
        conn.request(method, path, headers={"Host": host, **headers})
        response = conn.getresponse()
        body = response.read()
        assert response.status in ((status,) if isinstance(status, int) else status), (
            method, path, response.status, status, body[:100]
        )
        return response, body

    try:
        assert get("/")[1] == b"home"
        assert get("/sub/")[1] == b"sub-index"
        for n in (16_384, 16_385):
            path = f"/{n}.txt"
            assert get(path)[1] == DATA[:n]
            assert get(path, 206, Range="bytes=0-7")[1] == DATA[:8]
            assert not get(path, method="HEAD")[1]
        assert get("/sub")[1] == b"sub-index"
        assert get("/sub/one%20two")[1] == b"ok"
        assert get("/route", host="spa.localhost")[1] == b"home"
        assert get("/sub/", host="spa.localhost")[1] == b"sub-index"
        get("/route", 404)
        get("/route", 404, host="other.localhost")
        get("/emptydir/", 404)
        get("/fifo", 404)
        for path in (
            "/%2e%2e/secret", "/%2fsecret", "/../secret", "/.kubio/secret",
            "/bad%00path", "/%5csecret", "/link", "/directory/secret", "/inside"
        ):
            get(path, (400, 404))
        assert get("/a.txt", 405, method="POST")[0].getheader("Allow") == "GET, HEAD"

        response, body = get("/a.txt?x=1")
        assert body == DATA and response.getheader("Content-Type").startswith("text/plain")
        etag = response.getheader("ETag")
        modified = response.getheader("Last-Modified")
        assert etag and modified and response.getheader("Vary") == "Accept-Encoding"
        head, body = get("/a.txt", method="HEAD")
        assert not body and head.getheader("Content-Length") == str(len(DATA))
        assert head.getheader("ETag") == etag
        assert not get("/a.txt", 304, **{"If-None-Match": "W/" + etag})[1]
        get("/a.txt", 304, **{"If-Modified-Since": modified})
        get("/a.txt", **{"If-None-Match": '"old"', "If-Modified-Since": modified})
        get("/a.txt", 412, **{"If-Match": "W/" + etag})
        get("/a.txt", 412, **{"If-Unmodified-Since": "Thu, 01 Jan 1970 00:00:00 GMT"})

        response, body = get("/a.txt", 206, Range="bytes=1-4", **{"If-Range": etag, "Accept-Encoding": "gzip"})
        assert body == DATA[1:5] and response.getheader("Content-Range") == f"bytes 1-4/{len(DATA)}"
        assert response.getheader("Content-Encoding") is None
        assert get("/a.txt", 206, Range="bytes=-3")[1] == DATA[-3:]
        assert get("/a.txt", Range="bytes=-3", **{"If-Range": '"old"'})[1] == DATA
        assert get("/a.txt", Range="bytes=0-1,5-7")[1] == DATA
        response, body = get("/a.txt", 416, Range=f"bytes={len(DATA)}-")
        assert response.getheader("Content-Range") == f"bytes */{len(DATA)}" and not body
        get("/empty", 416, Range="bytes=0-")

        for coding, decompress in [("gzip", gzip.decompress), ("zstd", zstd_convert)]:
            headers = {"Accept-Encoding": coding}
            response, body = get("/a.txt", **headers)
            assert response.getheader("Content-Encoding") == coding and decompress(body) == DATA
            validator = response.getheader("ETag")
            assert validator.startswith("W/") and validator != etag
            get("/a.txt", 304, **headers, **{"If-None-Match": validator})
            head, body = get("/a.txt", method="HEAD", **headers)
            assert not body and head.getheader("Content-Encoding") == coding
            response, body = get("/pre.txt", **headers)
            assert response.getheader("Content-Length") == str(len(body)) and decompress(body) == DATA
            assert not response.getheader("ETag").startswith("W/")
            if coding == "gzip":
                assert body == GZIP
            response, body = get("/", host="proxy.localhost", **headers)
            assert response.getheader("Content-Encoding") == coding and decompress(body) == DATA
            assert "Origin" in response.getheader("Vary") and "Accept-Encoding" in response.getheader("Vary")
            assert not response.getheader("ETag")

        assert get("/a.txt", **{"Accept-Encoding": "gzip;q=0, zstd;q=0"})[1] == DATA
        assert get("/a.txt", **{"Accept-Encoding": "gzip;q=0.3, zstd"})[0].getheader("Content-Encoding") == "zstd"
        get("/a.txt", 406, **{"Accept-Encoding": "identity;q=0, *;q=0"})
        assert get("/a.txt", **{"Accept-Encoding": "gzip", "Cache-Control": "no-transform"})[1] == DATA
        assert get("/encoded", host="proxy.localhost", **{"Accept-Encoding": "gzip"})[1] == GZIP
        for path in ("/passthrough", "/events"):
            assert get(path, host="proxy.localhost", **{"Accept-Encoding": "gzip"})[1] == DATA
    finally:
        conn.close()


def run(base, backend):
    public = base / "public"
    public.mkdir()
    (public / "sub").mkdir()
    (public / "sub" / "one two").write_bytes(b"ok")
    (public / "sub" / "index.html").write_bytes(b"sub-index")
    (public / "index.html").write_bytes(b"home")
    (public / "emptydir").mkdir()
    (public / "empty").touch()
    os.mkfifo(public / "fifo")
    (public / ".kubio").mkdir()
    (public / ".kubio" / "secret").write_bytes(b"private")
    (base / "secret").write_bytes(b"private")
    (public / "link").symlink_to("../secret")
    (public / "inside").symlink_to("index.html")
    (public / "directory").symlink_to("..")
    (public / "a.txt").write_bytes(DATA)
    for n in (16_384, 16_385):
        (public / f"{n}.txt").write_bytes(DATA[:n])
    (public / "pre.txt").write_bytes(DATA)
    (public / "pre.txt.gz").write_bytes(GZIP)
    (public / "pre.txt.zst").write_bytes(zstd_convert(DATA, True))
    (public / "a.txt.gz").write_bytes(gzip.compress(b"stale"))
    os.utime(public / "a.txt.gz", (1, 1))

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = base / "files.toml"
    docs = Path(__file__).resolve().parents[1] / "docs/files.md"
    config.write_text(docs.read_text().split("```toml", 1)[1].split("```", 1)[0])
    subprocess.run([BINARY, "check", "-c", config], check=True, capture_output=True, timeout=5)
    source = f'''
[server]
http_listen = "127.0.0.1:{port}"
[[site]]
host = "localhost"
tls = "off"
compress = true
[[site.route]]
files = {{ root = "./public" }}
[[site]]
host = "spa.localhost"
tls = "off"
[[site.route]]
files = {{ root = "./public", index = "index.html", try_files = ["/missing", "/index.html"] }}
[[site]]
host = "proxy.localhost"
tls = "off"
compress = true
proxy = "http://127.0.0.1:{backend}"
'''
    for old, new in (("./public", "."), ("index.html", "../secret"), ("/missing", "/../secret")):
        config.write_text(source.replace(old, new))
        check = subprocess.run([BINARY, "check", "-c", config], capture_output=True, timeout=5)
        assert check.returncode != 0 and b"files" in check.stderr
    config.write_text(source)
    with subprocess.Popen([BINARY, "run", "-c", config]) as server:
        try:
            for _ in range(150):
                if server.poll() is not None:
                    raise RuntimeError("kubio exited during startup")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.02)
            exercise(port)
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                raise
        assert server.returncode == 0


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="kubio-files-") as tmp, \
            http.server.HTTPServer(("127.0.0.1", 0), Upstream) as mock:
        thread = threading.Thread(target=mock.serve_forever, daemon=True)
        thread.start()
        try:
            run(Path(tmp), mock.server_port)
        finally:
            mock.shutdown()
            thread.join()
    print("M2 static, validators, range, gzip, zstd, isolation OK")
