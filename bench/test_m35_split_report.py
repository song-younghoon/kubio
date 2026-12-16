"""Check pair gates without starting any of the roles."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import m35_hosts as hosts
from m35_score import compare_blocks
from m35_split_report import score
from test_m35_hosts import FIX, fixture


class Comparison(unittest.TestCase):
    def test_boundary(self):
        a = {"cpu": 100, "rps": 100, "p99": 1, "slo": True, "errors": 0}
        b = dict(a, cpu=105, rps=95, p99=2)
        fields = ("cpu", "rps", "p99")
        self.assertEqual(
            compare_blocks([a] * 4, [b] * 4, "W", fields)["alerts"], ["direction"]
        )
        self.assertEqual(
            compare_blocks(
                [a] * 4, [dict(b, cpu=106, rps=94, p99=2.1)] * 3 + [a], "F", fields
            )["alerts"],
            ["cpu", "rps", "p99"],
        )
        with self.assertRaises(ValueError):
            compare_blocks([a] * 4, [b] * 3, "W", fields)

    def test_synthetic(self):
        spec = hosts.read(hosts.EXAMPLE)
        samples = {r["job"]["case"]: r for r in hosts.read(FIX / "main.json")["rows"]}
        with (
            tempfile.TemporaryDirectory() as d,
            patch("socket.socket", side_effect=AssertionError),
        ):
            for j in hosts.campaign(spec)["jobs"]:
                fixture(j, Path(d) / j["id"], samples.get(j["case"]))
            result = score(spec, Path(d))
            self.assertEqual(result["topology"], "not-approved")
            for item in result["comparisons"].values():
                self.assertEqual(item["K/X"]["alerts"], [])
                self.assertEqual(item["K/X"]["median_pct"]["rps"], 0)


if __name__ == "__main__":
    unittest.main()
