"""Offline checks for budgeting, proof obligations, and interrupted runs."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest import mock

import h2.config
import h2.connection
import h2.events

import capacity
from connections import Multiplex, config


class Capacity(unittest.TestCase):
    def test_limits(self):
        for mode, counts in capacity.BOUNDARY.items():
            for n in counts:
                with self.subTest(mode=mode, count=n):
                    plan = capacity.budget(mode, n, False)
                    expected = 0 if n in (1024, 2048) else 32
                    self.assertEqual(min(plan["kubio_headroom"].values()), expected)
                    self.assertEqual(plan["kubio_slots"], 2048)
        active = capacity.budget("h1_active", 10000, True)
        self.assertEqual(active["held_upstream"], 10000)
        self.assertEqual(active["kubio_headroom"], dict(connections=32, requests=32, upstream=32))
        multiplex = capacity.budget("h2_streams", 10000, True)
        self.assertEqual(multiplex["front_tcp"], 313)
        self.assertEqual(multiplex["held_upstream"], 10000)

    def test_preflight(self):
        plan = capacity.budget("h1_active", 10000, True)
        meta = dict(fd_limit=[32768, 32768], ephemeral_range=[32768, 60999], somaxconn=4096)
        def reason(**changes):
            return capacity.preflight(plan, meta | changes, 16*1024*1024)
        self.assertIsNone(reason())
        self.assertEqual(reason(fd_limit=[4096, 32768]), "fd limit")
        self.assertEqual(reason(ephemeral_range=[30000, 40000]), "ephemeral range")
        self.assertEqual(reason(somaxconn=32), "accept queue")
        self.assertEqual(capacity.preflight(plan, meta, 1000), "available memory")

    def test_slo(self):
        row = dict(ok=9990, errors=7, missed=3, timeouts=4, p99_ms=10)
        self.assertTrue(capacity.classify(row, 1))
        self.assertTrue(capacity.classify(row | dict(ok=19990), 1, 20000))
        self.assertEqual(row["error_rate"], .001)
        self.assertFalse(capacity.classify(row | dict(ok=9989, missed=4), 1))
        self.assertFalse(capacity.classify(row | dict(p99_ms=10.01), 1))
        with self.assertRaises(AssertionError):
            capacity.classify(row | dict(timeouts=8), 1)
        with self.assertRaises(AssertionError):
            capacity.classify(row | dict(ok=0), 1)

    def test_held_and_api_share_a_pool(self):
        legacy = tomllib.loads(config("kubio", 1, 2, 3)[1])
        self.assertNotIn("/api", legacy["site"][0]["http_exceptions"])
        scaled = tomllib.loads(config("kubio", 1, 2, 3, capacity=True, slots=10032, max_in_flight=10032)[1])
        self.assertEqual(scaled["server"]["limits"]["connections"], 10032)
        self.assertEqual(scaled["server"]["limits"]["requests"], 10032)
        self.assertEqual(scaled["upstream"]["test"]["max_in_flight"], 10032)
        self.assertEqual([r["upstream"] for r in scaled["site"][0]["route"][1:]], ["test", "test"])

    def test_last_h2_connection(self):
        sock = mock.Mock()
        Multiplex(sock, 16)
        server = h2.connection.H2Connection(config=h2.config.H2Configuration(client_side=False))
        server.initiate_connection()
        events = server.receive_data(sock.sendall.call_args.args[0])
        self.assertEqual(sum(isinstance(e, h2.events.RequestReceived) for e in events), 16)

    def test_resume(self):
        meta = dict(stages={"h1_idle": [32]}, scaled=True, repeats=2, rate=10000, seconds=2,
                    certificate_sha256=capacity.sha(b"placeholder"),
                    fd_limit=[32768, 32768], ephemeral_range=[32768, 60999], somaxconn=4096)
        jobs = list(capacity.matrix(meta))
        self.assertEqual([j[-1] for j in jobs], ["kubio", "caddy", "caddy", "kubio"])
        visited = []
        def sample(folder, bins, meta, row):
            visited.append(row["server"])
            if len(visited) == 2:
                raise TimeoutError("test")
            point = dict(front_tcp=32, held=0)
            row.update(status="pass", verified=row["count"], slo=True,
                       probe=dict(ok=20000, missed=0, errors=0, timeouts=0, error_rate=0,
                                  p99_ms=1, protocol="HTTP/1.1", seconds=2),
                       before=point, after=point, released=dict(front_tcp=0, held=0),
                       kubio_active=[32, 0], reconnect_api=[200]*3)
        with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as tmp, \
                mock.patch("capacity.subprocess.run"), \
                mock.patch("capacity.sample", side_effect=sample), mock.patch("capacity.signal"), \
                mock.patch("capacity.available_kib", return_value=16*1024*1024), \
                contextlib.redirect_stdout(io.StringIO()):
            folder = Path(tmp)
            output = folder / "test.json"
            (folder / "leaf.pem").write_bytes(b"placeholder")
            with self.assertRaises(RuntimeError):
                capacity.run(folder, {}, meta, output, False)
            with self.assertRaises(ValueError):
                capacity.run(folder, {}, meta | dict(repeats=1), output, True)
            with self.assertRaises(FileExistsError):
                capacity.run(folder, {}, meta, output, False)
            capacity.run(folder, {}, meta, output, True)
            data = json.loads(output.read_text())
            self.assertTrue(data["complete"])
            self.assertEqual(len(data["aborted_attempts"]), 1)
            self.assertEqual(capacity.keys(data["rows"]), jobs)
            self.assertEqual(visited, ["kubio", "caddy", "caddy", "caddy", "kubio"])
            self.assertTrue(capacity.audit(data))
            data["rows"][1].update(status="skipped", available_kib=0, reason="available memory")
            data["complete"] = False
            output.write_text(json.dumps(data))
            capacity.run(folder, {}, meta, output, True)
            data = json.loads(output.read_text())
            self.assertTrue(capacity.audit(data))
            self.assertEqual(visited[5:], ["caddy"])
            self.assertEqual(len(data["previous_skips"]), 1)
            data["rows"][0]["probe"]["p99_ms"] = 12
            with self.assertRaises(AssertionError):
                capacity.audit(data)
            data["rows"] = data["rows"][1:]
            output.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                capacity.run(folder, {}, meta, output, True)


if __name__ == "__main__":
    unittest.main()
