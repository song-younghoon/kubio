import tempfile
import unittest
from pathlib import Path

from m22_5_verify import costs, elapsed


class ReplayTests(unittest.TestCase):
    def test_dry_run_and_total_count_toward_limits(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("main", "aux"):
                (root / (name + ".time")).write_text("149.90")
                (root / (name + ".dry.time")).write_text("0.10")
            self.assertEqual(elapsed(root, {"main": 150})["total"], 150)
            (root / "main.time").write_text("149.91")
            with self.assertRaisesRegex(ValueError, "wall time"):
                elapsed(root, {"main": 150})
            (root / "aux.time").write_text("180")
            with self.assertRaisesRegex(ValueError, "aggregate"):
                elapsed(root, {"main": 151, "aux": 181})

    def test_slo_applies_to_each_window(self):
        trial = {
            "case": "F",
            "arm": "X",
            "valid": True,
            "slo": True,
            "planned": 36000,
            "missed": 36,
            "errors": 0,
            "late": {"n": 0},
            "p99": 10,
            "rps": 11988,
            "cpu": 20,
            "fds": 64,
            "pss": 9000,
            "new_per_10k": 0,
        }
        self.assertEqual(costs([trial])["FX"]["slo_pass"], 1)
        for change in ({"p99": 10.001}, {"missed": 37}):
            with self.assertRaisesRegex(ValueError, "fixed load SLO"):
                costs([dict(trial, missed=0, p99=1), trial | change])
