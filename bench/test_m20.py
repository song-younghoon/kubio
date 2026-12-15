"""Offline tests. No server or network traffic, including the cleanup test."""

import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import m20
import m20_audit as audit
from m8_server import process


class Plan(unittest.TestCase):
    def test_deadlines_and_balance(self):
        for profile, count in (("smoke", 6), ("quick", 46), ("standard", 45)):
            p = m20.plan(profile, "KCNTP", 0.7)
            self.assertEqual(len(p["jobs"]), count)
            self.assertLessEqual(p["estimate_s"], p["budget"])
            if profile == "smoke":
                continue
            for case in "WMDT" if profile == "quick" else "HFS":
                orders = [
                    [
                        j["arm"]
                        for j in p["jobs"]
                        if j["case"] == case and j["block"] == b and j["arm"] != "direct"
                    ]
                    for b in range(1, 3 if profile == "quick" else 4)
                ]
                self.assertTrue(all(sorted(o) == sorted("KCNTP") for o in orders))
                if profile == "quick":
                    self.assertEqual(orders[0], orders[1][::-1])
                else:
                    for a in "KCNTP":
                        positions = [o.index(a) for o in orders]
                        self.assertEqual(sum(positions), 6)
                        self.assertGreater(len(set(positions)), 1)
                    for a in "PN":
                        self.assertEqual({o.index(a) < o.index("K") for o in orders}, {True, False})

    def test_reduction_never_selects_trials(self):
        p = m20.plan("standard", "KCNTP", 3.8)
        self.assertEqual(p["omit"], ["PF"])
        self.assertFalse(any(j["arm"] == "P" and j["case"] == "F" for j in p["jobs"]))
        p = m20.plan("quick", "KCNTP", 1)
        self.assertEqual(p["omit"], ["T"])
        self.assertFalse(any(j["case"] == "T" for j in p["jobs"]))

    def test_absent_pgo(self):
        p = m20.plan("standard", "KCNT", 0.7)
        self.assertEqual(len(p["jobs"]), 36)
        self.assertFalse(any(j["arm"] == "P" for j in p["jobs"]))

    def test_checkpoint(self):
        jobs = m20.schedule("L3", "KCNTP")
        row = {"job": jobs[0]}
        row["digest"] = m20.fingerprint(row)
        m20.check_prefix({"rows": [row]}, jobs)
        for data in (
            {"rows": [row, row]},
            {"rows": [dict(row, job=jobs[1])]},
            {"rows": [dict(row, elapsed_s=9)]},
            {"rows": [row], "complete": True},
        ):
            with self.assertRaises(ValueError):
                m20.check_prefix(data, jobs)

    def test_process_cleanup(self):
        with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as tmp:
            with (
                self.assertRaises(KeyboardInterrupt),
                process(
                    [sys.executable, "-c", "import time; time.sleep(10)"],
                    Path(tmp),
                    [min(os.sched_getaffinity(0))],
                    False,
                ) as proc,
            ):
                raise KeyboardInterrupt
            self.assertIsNotNone(proc.poll())
            self.assertFalse(Path("/proc", str(proc.pid)).exists())

    def test_interruption(self):
        with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as tmp:
            path = Path(tmp) / "L1.json"
            meta = {"products": {"K": {"sha256": "abc"}}, "absent": {}}

            def interrupt(folder, row, *unused):
                row["warmup"] = 1
                raise KeyboardInterrupt

            with (
                patch.object(m20, "work", return_value=Path(tmp)),
                patch.object(m20, "preflight", return_value=(meta, {})),
                patch.object(m20, "sample", side_effect=interrupt),
                patch("builtins.print"),
            ):
                old_alarm = m20.signal.getsignal(m20.signal.SIGALRM)
                self.addCleanup(m20.signal.signal, m20.signal.SIGALRM, old_alarm)
                m20.run("smoke", path, True, False)
                with self.assertRaises(KeyboardInterrupt):
                    m20.run("smoke", path, False, False)
                d = json.loads(path.read_text())
                self.assertFalse(d["in_flight"])
                self.assertFalse(d["complete"])
                self.assertEqual(d["rows"], [])
                self.assertEqual(d["interruptions"][0]["partial"]["warmup"], 1)
                self.assertGreater(d["elapsed_s"], 0)
                m20.run("smoke", path, True, True)
                meta["products"]["K"]["sha256"] = "wrong"
                with self.assertRaises(ValueError):
                    m20.run("smoke", path, True, True)
                self.assertEqual(len(list(Path(tmp).iterdir())), 2)


class Audit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = m20.HERE / "results/m20"
        cls.raw = json.loads((root / "L1.json").read_text())
        cls.seal = json.loads((root / "L1.plan.json").read_text())
        cls.meta = cls.raw["meta"]

    def test_stage(self):
        self.assertEqual(len(audit.audit_stage(self.raw, self.seal, None, 29, 1.2)), 6)
        for indices in ([0], [0, 0], [1, 0]):
            with self.assertRaises(ValueError):
                audit.audit_stage(
                    dict(self.raw, rows=[self.raw["rows"][i] for i in indices]), self.seal, None, 29, 1.2
                )

    def test_cpu(self):
        scopes = [
            {
                "cgroup": k,
                "user_s": 0.125,
                "system_s": 0.25,
                "cpu_s": 0.375,
                "usage_s": 0.375,
                "threads": [{"runtime_ns": 10**9}],
            }
            for k in ("one", "two")
        ]
        self.assertEqual(audit.cpu_seconds(scopes), 0.75)
        with self.assertRaises(ValueError):
            audit.cpu_seconds([scopes[0], scopes[0]])

    def test_swapped_or_missing(self):
        for variant in ("swap", "missing", "different"):
            meta = copy.deepcopy(self.meta)
            if variant == "swap":
                meta["products"]["P"] = meta["products"]["K"]
            if variant == "missing":
                del meta["products"]["P"]
            if variant == "different":
                meta["templates"]["P"]["kubio.toml"] += "x"
            with self.assertRaises(ValueError):
                audit.identities(meta)

    def test_windows_and_origin(self):
        for field, key, bad in [
            ("metrics", "ok", 0),
            ("metrics", "verified_bytes", 3),
            ("forward", "uri", "/other"),
            ("upstream", "calls", 1),
            ("window_ns", "elapsed", 42),
            ("secure", "h2", {}),
        ]:
            r = copy.deepcopy(self.raw["rows"][0])
            r[field][key] = bad
            with self.assertRaises(ValueError, msg=key):
                audit.sample(r, self.meta, self.raw["cfg"])

    def test_all_workers(self):
        r = next(r for r in self.raw["rows"] if r["job"]["arm"] == "N")
        self.assertEqual(sum(audit.workers(r)["nginx_ok"]), r["metrics"]["ok"])
        with self.assertRaises(ValueError):
            audit.workers(dict(r, owners={}))

    def test_pooled_percentile(self):
        # One slow request out of a thousand does not move the 99th percentile.
        stats = audit.pooled({500000: 999, 50000000: 1})
        self.assertEqual(stats, {"ok": 1000, "p50": 0.5, "p95": 0.5, "p99": 0.5})
        with self.assertRaises(ValueError):
            audit.pooled({})

    def test_no_denominator(self):
        self.assertEqual(audit.headroom([]), {"H": None, "W": None, "D": None})
