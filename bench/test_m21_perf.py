"""Offline tests. No listeners, load or product binaries required."""

import json
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import m21_perf as runner
from m21_perf_report import (
    M20,
    connections,
    historical,
    paired,
    sample,
    scrapes,
    validate,
)


class Schedule(unittest.TestCase):
    def test_budget_order_and_scrape_control(self):
        cfg = runner.plan()
        jobs = cfg["jobs"]
        self.assertEqual(len(jobs), 30)
        self.assertEqual(cfg["budget"], 150)
        self.assertEqual(cfg["warmup"], 1)
        self.assertEqual(cfg["duration"], 3)
        self.assertLessEqual(cfg["estimate_s"], cfg["budget"])
        self.assertEqual([j["case"] for j in jobs if j["arm"] == "direct"], ["H", "W"])
        for case in "HWF":
            batch = [j for j in jobs if j["case"] == case and j["group"] == "main"]
            self.assertEqual("".join(j["arm"] for j in batch), "ABBABAAB")
            self.assertFalse(any(j["scrape"] for j in batch))
        scrape = [j for j in jobs if j["group"] == "scrape"]
        self.assertEqual([j["scrape"] for j in scrape], [False, True, True, False])
        self.assertTrue(all(j["arm"] == "B" and j["case"] == "F" for j in scrape))

    def test_locked_dry_run_and_partial_cleanup(self):
        expected = {"schema": "m21-perf", "meta": {}, "cfg": runner.plan()}
        with (
            TemporaryDirectory() as directory,
            patch.object(runner, "prepare", return_value=(expected, {})),
            patch.object(runner, "trial", side_effect=TimeoutError("interrupt")) as trial,
            patch.object(runner, "work", return_value=Path(directory)),
            redirect_stdout(StringIO()),
        ):
            path = Path(directory) / "perf.json"
            with self.assertRaisesRegex(ValueError, "dry-run"):
                runner.run(path, False, False)
            runner.run(path, True, False)
            trial.assert_not_called()
            with self.assertRaisesRegex(TimeoutError, "interrupt"):
                runner.run(path, False, False)
            raw = json.loads(path.read_text())
            self.assertFalse(raw["complete"])
            self.assertFalse(raw["in_flight"])
            self.assertEqual(raw["interruptions"][0]["still_present"], [])
            self.assertEqual(raw["interruptions"][0]["partial"]["job"], expected["cfg"]["jobs"][0])
            with self.assertRaisesRegex(ValueError, "complete"):
                validate(raw, expected, expected["cfg"])
            raw["elapsed_s"] = 29
            path.write_text(json.dumps(raw))
            with self.assertRaisesRegex(ValueError, "insufficient remaining budget"):
                runner.run(path, False, True)
            trial.assert_called_once()

    def test_adapter_keeps_arm_on_failure(self):
        job = runner.schedule()[3]
        row = {"job": job}

        def fail(folder, raw, cfg, bins, meta):
            self.assertEqual(raw["job"]["arm"], "K")
            self.assertEqual(bins["K"], "kubio-B")
            self.assertEqual(meta["templates"]["K"], "fixture")
            raw["new_metric"] = 12
            raise ValueError("stop")

        with patch.object(runner, "sample", fail), self.assertRaisesRegex(ValueError, "stop"):
            runner.trial(None, row, {}, {"B": "kubio-B"}, {"templates": {"B": "fixture"}})
        self.assertIs(row["job"], job)
        self.assertEqual(row["new_metric"], 12)


class Audit(unittest.TestCase):
    def test_original_ledger(self):
        history = historical()
        self.assertEqual(history["K"]["new"]["counts"], [1878, 3601])
        self.assertEqual(history["P"]["unused"]["counts"], [33, 177])
        self.assertEqual(history["K"]["unused"]["total"], 181)
        self.assertEqual(history["P"]["new"]["total"], 9006)
        self.assertAlmostEqual(history["K"]["new"]["median_per_10k"], 128.751, places=3)
        self.assertAlmostEqual(history["K"]["new"]["pooled_per_10k"], 126.223, places=3)

    def test_different_denominators(self):
        rows = [
            {"ok": 100, "new": 5, "unused": 1, "new_per_10k": 500},
            {"ok": 900, "new": 9, "unused": 0, "new_per_10k": 100},
        ]
        data = connections(rows)
        self.assertEqual(data["new"]["median_per_10k"], 300)
        self.assertEqual(data["new"]["pooled_per_10k"], 140)
        self.assertEqual(data["unused"]["per_10k"], [100, 0])
        rows[0]["new_per_10k"] = 140
        with self.assertRaisesRegex(ValueError, "denominator"):
            connections(rows)
        rows[1]["ok"] = 0
        with self.assertRaisesRegex(ValueError, "zero"):
            connections(rows)

    def test_sample_replay_and_thresholds(self):
        raw = json.loads((M20 / "L2.json").read_text())
        r = next(r for r in raw["rows"] if r["job"]["arm"] == "K" and r["job"]["case"] == "W")
        meta = raw["meta"]
        for name in ("paths", "templates"):
            meta[name]["A"] = meta[name]["K"]
        r["job"]["arm"] = "A"
        original = sample(r, meta, raw["cfg"])
        self.assertEqual(original["new"], 1878)
        before = [
            {
                **original,
                "cpu": 100,
                "rps": 100,
                "p99": 1,
                "block": i,
                "server_wait_ms": 0,
                "client_wait_ms": 0,
                "origin_wait_ms": 0,
            }
            for i in range(1, 5)
        ]
        after = [{**s, "cpu": 105, "rps": 95, "p99": 2} for s in before]
        self.assertFalse(any(paired(before, after)["alerts"].values()))
        for i in range(2):
            after[i].update(cpu=106, rps=94, p99=2.001)
        self.assertTrue(all(paired(before, after)["alerts"].values()))
        for i in range(2, 4):
            after[i].update(cpu=100, rps=100)
        self.assertFalse(paired(before, after)["alerts"]["cpu"])
        with self.assertRaisesRegex(ValueError, "incomplete"):
            paired(before, after[::-1])

    def test_scrapes_are_bounded_in_time_and_request_count(self):
        def event(i):
            return {
                "start_ns": i * 500000000,
                "end_ns": i * 500000000 + 1000,
                "payload": f"kubio_requests_total {i * 1000}\nkubio_other 42\n",
            }

        row = {
            "job": {"scrape": True},
            "warmup": {"started": 1000},
            "metrics": {"started": 2000},
            "window_ns": {"sent": 500100000, "received": 2000000000},
            "scrapes": [event(i) for i in range(1, 5)],
        }
        self.assertEqual(scrapes(row), {"count": 2, "intervals_ms": [500], "requests_total": [2000, 3000]})
        row["scrapes"][2]["payload"] = "kubio_requests_total 3002\n"
        with self.assertRaisesRegex(ValueError, "tracking"):
            scrapes(row)
        row["job"]["scrape"] = False
        with self.assertRaisesRegex(ValueError, "unexpected"):
            scrapes(row)


if __name__ == "__main__":
    unittest.main()
