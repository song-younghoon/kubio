"""Ticket and decision boundary tests. No sockets or builds."""

import struct
import unittest
from collections import Counter

from experiment import passed
from m20_counts import _bucket
from m22_perf import plan
from m22_report import compare, ledger, pct, tails


class Replay(unittest.TestCase):
    def setUp(self):
        self.metrics = {
            "planned": 3,
            "duration_ns": 250000,
            "drain_ns": 0,
            "missed": 1,
            "ok": 1,
            "errors": 1,
            "after_window_ok": 1,
            "after_window_errors": 0,
            "histogram": {str(_bucket(250000)): 1},
            "launch_p99_ms": _bucket(10) / 1e6,
            "p99_ms": _bucket(250000) / 1e6,
            "service_p99_ms": _bucket(249990) / 1e6,
        }
        self.raw = struct.pack(
            "<12q", 0, 10, 250000, 1, 83333, 90000, 100000, 2, 0, 0, 0, 0
        )

    def test_missed_and_cancelled_are_not_successes(self):
        self.assertEqual(ledger(self.raw, self.metrics), [(250000, 10, 249990, 0)])

    def test_reject_corrupt_grid_and_deadlines(self):
        for index, value in (
            (0, 1),
            (1, 250000),
            (2, 250001),
            (3, 2),
            (4, 83000),
            (7, 3),
            (10, 1),
        ):
            with self.subTest(index=index), self.assertRaises(ValueError):
                data = bytearray(self.raw)
                struct.pack_into("<q", data, index * 8, value)
                ledger(data, self.metrics)

    def test_identical_marginals_different_requests(self):
        def paired(reverse):
            return [
                (d + r, d, r, i)
                for i, (d, r) in enumerate(
                    zip([8, 2], [2, 8] if reverse else [8, 2], strict=True)
                )
            ]

        a, b = paired(False), paired(True)
        for i in (1, 2):
            self.assertEqual(pct([v[i] for v in a], 99), pct([v[i] for v in b], 99))
        self.assertNotEqual(pct([v[0] for v in a], 99), pct([v[0] for v in b], 99))
        self.assertNotEqual(
            tails(a)["top"]["D"]["share"], tails(b)["top"]["D"]["share"]
        )

    def test_strict_thresholds_and_overlap(self):
        events = [
            ((d + r) * 10**6, d * 10**6, r * 10**6, i)
            for i, (d, r) in enumerate([(0, 10), (1, 11), (12, 11), (11, 1), (10, 1)])
        ]
        t = tails(events)
        self.assertEqual(
            t["late"]["over10"], Counter(D_only=1, R_only=1, both=1, sum_only=1)
        )
        self.assertEqual(t["top"]["over10"]["both"], 1)
        self.assertTrue(
            passed({"ok": 35964, "missed": 36, "errors": 0, "p99_ms": 10}, 36000)
        )
        self.assertFalse(
            passed({"ok": 35963, "missed": 36, "errors": 1, "p99_ms": 10}, 36000)
        )

    def test_alerts_require_both_pairs_strictly(self):
        left = [
            {
                "block": n,
                "case": "H",
                "rps": 100,
                "cpu": 100,
                "p99": 1,
                "pss": 1,
                "fds": 1,
                "client_cores": 1,
            }
            for n in (1, 2)
        ]
        right = [{**r, "cpu": 106, "rps": 94, "p99": 2.1} for r in left]
        self.assertTrue(all(compare(left, left, right)["alerts"].values()))
        right[0].update(cpu=105, rps=95, p99=2)
        self.assertFalse(any(compare(left, left, right)["alerts"].values()))

    def test_schedule(self):
        for stage, order in (("split", "ABBA BAAB"), ("final", "BXXB XBBX")):
            jobs = plan(stage)["jobs"]
            self.assertEqual(
                "".join(
                    j["arm"] for j in jobs if j["group"] == "main" and j["case"] == "F"
                ),
                order.replace(" ", ""),
            )
            self.assertLessEqual(plan(stage)["estimate_s"], plan(stage)["budget"])
