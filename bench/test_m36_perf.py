"""Offline checks for conservative L2 boundaries and K/B comparisons."""

import unittest

from m36_perf import classify, plan
from m36_perf_verify import METRICS, NS, summarize, verify_order


class Timing(unittest.TestCase):
    def test_uncertain_boundaries(self):
        # 80 ns of command/response delay, 120 ns drain, 3s score.
        window = {"sent": 100, "received": 3 * NS + 300, "elapsed": 3 * NS + 120}
        for begin, end, expected in [
            (15, 20, "armed"),
            (125, 180, "start_edge"),
            (180, 200, "score"),
            (3 * NS, 3 * NS + 99, "score"),
            (3 * NS, 3 * NS + 101, "end_edge"),
            (3 * NS + 299, 3 * NS + 300, "end_edge"),
            (3 * NS + 300, 3 * NS + 301, "drained"),
        ]:
            with self.subTest(begin=begin, end=end):
                self.assertEqual(
                    classify({"t_ns": begin, "end_ns": end}, window), expected
                )

    def test_order(self):
        cfg = plan()
        rows = [{"job": j} for j in cfg["jobs"]]
        run = {"cfg": cfg, "rows": rows}
        self.assertEqual(len(rows), 32)
        self.assertLessEqual(cfg["estimate_s"], cfg["budget"])
        verify_order(run)
        rows[4], rows[5] = rows[5], rows[4]
        cfg["jobs"] = [r["job"] for r in rows]
        with self.assertRaises(ValueError):
            verify_order(run)

    def test_delta_gate(self):
        base = dict.fromkeys(METRICS, 100)
        base.update(slo=True, errors=0, fds=16)
        samples = [{**j, **base} for j in plan()["jobs"]]
        for item in samples:
            if item["arm"] == "B":
                item.update(pss=105, cpu=105, rps=95, p99=200)
            if item["group"] == "historical":
                item.update(pss=1000, slo=False, errors=1)
        self.assertEqual(summarize(samples, "W")["alerts"], ["direction"])
        self.assertEqual(summarize(samples, "F")["alerts"], [])
        for item in samples:
            if item["case"] == "H" and item["arm"] == "B" and item["block"] <= 3:
                item.update(pss=106, cpu=106, rps=94, p99=201)
        result = summarize(samples, "H")
        self.assertEqual(result["savings_kib"], [-6, -6, -6, -5])
        self.assertEqual(set(result["alerts"]), {"pss", "cpu", "rps", "p99"})


if __name__ == "__main__":
    unittest.main()
