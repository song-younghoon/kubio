"""TLS harness checks using only local socket pairs and ephemeral test keys."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import contextlib
import http.client
import os
from pathlib import Path
import socket
import ssl
import tempfile
import unittest
from unittest.mock import patch

import tls_bench as bench


class TLSCosts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"])
        cls.addClassCleanup(tmp.cleanup)
        cls.folder = Path(tmp.name)
        bench.certificates(cls.folder, None)

    def server(self, protocol="http/1.1"):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.folder / "leaf.pem", self.folder / "leaf.key")
        ctx.set_alpn_protocols([protocol])
        return ctx

    @contextlib.contextmanager
    def serve(self, ctx, n=1):
        left, right = socket.socketpair()
        left.settimeout(2)
        right.settimeout(2)

        def respond():
            with ctx.wrap_socket(right, server_side=True) as tls:
                for _ in range(n):
                    request = b""
                    while not request.endswith(b"\r\n\r\n"):
                        part = tls.recv(4096)
                        assert part
                        request += part
                    tls.sendall(bench.c.RESPONSE.replace(b"close", b"keep-alive"))

        def inject(client):
            client.sock = left

        with left, right, ThreadPoolExecutor(1) as pool:
            reply = pool.submit(respond)
            with patch.object(http.client.HTTPConnection, "connect", inject):
                yield
            reply.result(timeout=2)

    def test_full_handshake_and_reuse(self):
        for mode in ("full", "reuse"):
            counts, groups, hist = Counter(), Counter(), defaultdict(Counter)
            n = 1 if mode == "full" else 2
            with self.serve(self.server(), n), contextlib.closing(bench.Client(self.folder, "p256", mode)) as client:
                for _ in range(n):
                    client.request(0, counts, groups, hist)
            self.assertEqual(counts["ok"], n)
            self.assertEqual(counts["resumed"], 0)
            self.assertEqual(groups, {"secp256r1": 1} if n == 1 else {})
            self.assertTrue(all(sum(v.values()) == n for v in hist.values()))
            self.assertEqual("tls" in hist, n == 1)
            self.assertIn("first_byte_from_get", hist)

    def test_resumption_then_rotated_server_fallback(self):
        ctx = self.server()
        counts, groups, hist = Counter(), Counter(), defaultdict(Counter)
        with contextlib.closing(bench.Client(self.folder, "default", "resume")) as client:
            with self.serve(ctx):
                client.request(0, Counter(), Counter(), defaultdict(Counter))
            with self.serve(ctx):
                client.request(0, counts, groups, hist)
            with self.serve(self.server()):
                client.request(0, counts, groups, hist)
        self.assertEqual(counts["resumed"], 1)
        self.assertEqual(counts["full"], 1)
        self.assertEqual(counts["fallback_full"], 1)
        self.assertEqual(counts["ok"], 1)
        self.assertEqual(sum(hist["total"].values()), 1)
        self.assertEqual(sum(groups.values()), 2)

    def test_forced_retry(self):
        server = self.server()
        server.set_ecdh_curve("secp384r1")
        counts, groups = Counter(), Counter()
        with self.serve(server), contextlib.closing(bench.Client(self.folder, "default", "full")) as client:
            client.request(0, counts, groups, defaultdict(Counter))
        self.assertEqual(groups, {"secp384r1": 1})
        self.assertEqual(counts["hrr"], 1)

    def test_wrong_alpn(self):
        with self.serve(self.server("h2"), 0), self.assertRaises(AssertionError):
            bench.Client(self.folder, "default", "full").open(0)

    def test_resume_accounting(self):
        spec = {"mode": "resume", "repeat": 0}
        row = dict(spec, seconds=1, timeouts=0, errors=0, full=1, resumed=1, hrr=0,
                   groups={"secp256r1": 2}, ok=1, fallback_full=1, latency={"total": {}})
        bench.validate([row], [spec], False)
        for bad in [dict(ok=2), dict(groups={}), dict(repeat=1), dict(fallback_full=0)]:
            with self.assertRaises(ValueError):
                bench.validate([{**row, **bad}], [spec], False)


if __name__ == "__main__":
    unittest.main()
