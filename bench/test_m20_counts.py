"""Offline M20 accounting tests. Fixtures do not start a client or server."""

import unittest
from copy import deepcopy
from hashlib import sha256

from m20_counts import check_window

PORT = 8111
FAST = 262143
SLOW = 524287


def fixture(case="H", warm=False, faults=False):
    """One second of synthetic events, with a single late item per lane."""
    width = 128 if case == "W" else 32
    conns = {"S": 1, "M": 4}.get(case, width)
    groups = {"S": 1, "M": 4}.get(case, 2)
    planned = 12000 if case == "F" else 0
    elapsed = 1.0001
    size = 65536 if case == "D" else 1024
    h2 = case in ("S", "M")
    missed = int(faults and case == "F")
    failures = 3 if faults else 0
    lost = failures + missed
    unavailable = int(faults and case == "W")

    def totals(sent, count, failed, missed, late):
        ok = count - failed - missed
        return {
            "ok": ok,
            "errors": failed,
            "missed": missed,
            "started": count - missed,
            "planned": sent,
            "reused": ok - (late * conns // groups if warm else 0),
            "seconds": elapsed,
            "rps": ok / elapsed,
            "histogram": {str(FAST): ok},
            "p50_ms": FAST / 1e6,
            "p95_ms": FAST / 1e6,
            "p99_ms": FAST / 1e6,
            "launch_p99_ms": 1e-6,
            "service_p99_ms": FAST / 1e6,
            "after_window_ok": late - int(bool(failed)),
            "after_window_errors": int(bool(failed)),
            "timeouts": int(bool(failed)),
            "bad_status": int(bool(failed)),
            "http_503": unavailable if failed else 0,
            "invalid_response": int(bool(failed)),
            "transport_errors": int(bool(failed)),
        }

    per_socket = 12000 // conns if planned else 100
    m = totals(planned, per_socket * conns, failures, missed, groups)
    m.update(
        event="ready" if warm else "result",
        duration_ns=1_000_000_000,
        drain_ns=100000,
        gomaxprocs=4,
        body_bytes=size,
        verified_bytes=size * m["ok"],
        sha256=sha256(b"0123456789abcdef" * (size // 16)).hexdigest(),
        protocol="HTTP/2.0" if h2 else "HTTP/1.1",
        tls_version="TLS 1.3" if h2 or case == "T" else "",
        alpn="h2" if h2 else "http/1.1" if case == "T" else "",
        client_connections=conns,
        lanes=[],
        sockets=[],
    )
    for i in range(groups):
        lane = totals(
            planned // groups, per_socket * conns // groups, failures if not i else 0, missed if not i else 0, 1
        )
        m["lanes"].append(dict(lane, port=PORT))
    for i in range(conns):
        ok = per_socket - (lost if not i else 0)
        m["sockets"].append(
            {
                "port": PORT,
                "client_port": 20000 + i,
                "dials": 1,
                "lane": i % groups,
                "peak": width // conns,
                "concurrency": width // conns,
                "ok": ok,
                "errors": failures if not i else 0,
                "reused": ok - int(warm),
                "http_503": unavailable if not i else 0,
            }
        )
    return m


class DriverValidation(unittest.TestCase):
    def test_protocols_and_continuity(self):
        for case in "HFSWMDT":
            with self.subTest(case=case):
                warm = check_window(fixture(case, warm=True), case, 1, PORT)
                measure = check_window(fixture(case), case, 1, PORT)
                self.assertEqual(warm, measure)

    def test_pooled_histogram(self):
        # 32/1600 slow in lane 0, 0/1600 slow in lane 1. Overall p99 is
        # the fast bucket, even though lane 0's p99 is twice as large.
        m = fixture()
        for row in (m, m["lanes"][0]):
            row["histogram"][str(FAST)] -= 32
            row["histogram"][str(SLOW)] = 32
        m["lanes"][0]["p99_ms"] = SLOW / 1e6
        check_window(m, "H", 1, PORT)
        self.invalid(m, "H", p99_ms=(FAST + SLOW) / 2e6)
        self.invalid(m, "H", histogram={str(FAST): 3200})
        self.invalid(m, "H", histogram={str(FAST): 3168, str(SLOW - 1): 32})

    def invalid(self, m, case, **changes):
        for key, value in changes.items():
            trial = deepcopy(m)
            trial[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                check_window(trial, case, 1, PORT)

    def test_schedule_and_status(self):
        m = fixture("F", faults=True)
        self.assertEqual((m["started"], m["ok"], m["errors"], m["missed"]), (11999, 11996, 3, 1))
        check_window(m, "F", 1, PORT)
        self.invalid(
            m,
            "F",
            planned=11999,
            missed=4,
            bad_status=2,
            invalid_response=0,
            errors=4,
            http_503=1,
            started=12000,
            timeouts=3,
            after_window_errors=4,
            after_window_ok=32,
            transport_errors=True,
            verified_bytes=1024 * 11999,
            rps=12000,
        )
        m["lanes"][0]["after_window_ok"] = 1
        with self.assertRaises(ValueError):
            check_window(m, "F", 1, PORT)
        w = fixture("W", faults=True)
        check_window(w, "W", 1, PORT)
        self.invalid(w, "W", http_503=2, bad_status=0)

    def test_response_size_and_latency(self):
        m = fixture("D")
        self.invalid(
            m,
            "D",
            body_bytes=1024,
            verified_bytes=0,
            sha256="0" * 64,
            ok=0,
            seconds=0,
            drain_ns=-1,
            duration_ns=0,
            launch_p99_ms=float("nan"),
            p50_ms=0,
            p95_ms=1,
            service_p99_ms=1,
            rps=float("inf"),
            gomaxprocs=0,
            lanes=None,
        )
        del m["sha256"]
        with self.assertRaises(ValueError):
            check_window(m, "D", 1, PORT)

    def test_protocol_fallback_and_socket_attribution(self):
        for case in "SMT":
            m = fixture(case)
            self.invalid(m, case, tls_version="TLS 1.2", alpn="", protocol="HTTP/1.0")
            for key, value in [("lane", 5), ("peak", 0), ("dials", 2), ("reused", 0), ("port", 9999)]:
                s = deepcopy(m["sockets"])
                s[0][key] = value
                self.invalid(m, case, sockets=s)
        m["sockets"][0]["client_port"] = m["sockets"][1]["client_port"]
        with self.assertRaises(ValueError):
            check_window(m, case, 1, PORT)


if __name__ == "__main__":
    unittest.main()
