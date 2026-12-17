"""Offline M37 checks. No process, request, output or trusted live status required."""

import unittest
from copy import deepcopy

from m37_perf import plan
from m37_perf_verify import METRICS, feature_receipt, summarize, verify_order


def fixture(arm):
    enabled = arm == "N1"
    parity = {"x-forwarded-for": "192.0.2.42" if enabled else "127.0.0.1"}
    return {
        "job": {"arm": arm},
        "origin_events": {
            "initial": {
                "stats": {
                    "parity": parity,
                    "calls": 1,
                    "uri": "/api?parity",
                    "method": "GET",
                }
            },
            "after": {"stats": {"parity": parity.copy(), "calls": 34}},
        },
        "metrics": {"ok": 25, "errors": 0},
        "warmup": {"ok": 8, "errors": 0},
        "policy": [
            {
                "forwarded": 34,
                "direct": 0,
                "proxy_denied": 0,
                "acl_denied": 0,
                "invalid": 0,
                "oversize": 0,
                "limits": [
                    {
                        "name": "probe",
                        "max_clients": 32,
                        "entries": 1,
                        "allowed": 34,
                        "limited": 0,
                        "saturated": 0,
                        "reclaimed": 0,
                    }
                ],
            }
        ]
        if enabled
        else [],
    }


def points(case):
    base = {key: 100 for key in METRICS}
    return [
        dict(base, **job, fds=12, errors=0, slo=True)
        for job in plan()["jobs"]
        if job["case"] == case
    ]


class Tests(unittest.TestCase):
    def test_jobs(self):
        cfg = plan()
        rows = [{"job": j} for j in cfg["jobs"]]
        self.assertEqual(len(rows), 32)
        self.assertEqual(sum(r["job"]["ledger"] for r in rows), 10)
        self.assertLessEqual(cfg["estimate_s"], cfg["budget"])
        verify_order(rows)
        with self.assertRaises(ValueError):
            verify_order(rows[:-1])
        with self.assertRaises(ValueError):
            verify_order(rows[-1:] + rows[:-1])

    def test_guard_cost_separate_from_primary(self):
        h = points("H")
        for r in h:
            if r["arm"] == "N1":
                r.update(cpu=210, rps=80, p99=300, pss=120)
        self.assertEqual(summarize(h, "H")["alerts"], [])
        self.assertEqual(summarize(h, "H", True)["median_pct"]["cpu"], 110)
        with self.assertRaises(ValueError):
            summarize(h[:-1], "H", True)

    def test_thresholds(self):
        w = points("W")
        for r in w:
            if r["arm"] == "N0":
                r.update(cpu=105, rps=95, pss=105, p99=200)
        self.assertEqual(summarize(w, "W")["alerts"], ["direction"])
        for r in w:
            if r["arm"] == "N0" and r["block"] <= 3:
                r.update(cpu=106, rps=94, pss=106, p99=201)
        self.assertEqual(
            set(summarize(w, "W")["alerts"]),
            {"direction", "cpu", "rps", "pss_review", "p99"},
        )

    def test_policy_requires_both_receipt_and_debit(self):
        on = fixture("N1")
        self.assertEqual(feature_receipt(on)["debits"], 34)
        self.assertIsNone(feature_receipt(fixture("N0"))["debits"])
        for change in (
            lambda r: r["origin_events"]["after"]["stats"].update(calls=33),
            lambda r: r["policy"][0]["limits"][0].update(allowed=33),
            lambda r: r["policy"][0]["limits"][0].update(limited=1),
            lambda r: r["policy"][0].update(acl_denied=1),
            lambda r: r["metrics"].update(errors=1),
            lambda r: r.update(policy=[]),
            lambda r: r.update(origin_events=fixture("N0")["origin_events"]),
        ):
            row = deepcopy(on)
            change(row)
            with self.assertRaises(ValueError):
                feature_receipt(row)


if __name__ == "__main__":
    unittest.main()
