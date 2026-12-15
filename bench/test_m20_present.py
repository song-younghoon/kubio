"""Small synthetic report checks. No network, subprocesses or on-disk benchmark input."""

import unittest
from html.parser import HTMLParser

import m20_present as report


def sample(case="H", arm="K", block=1, rps=100000):
    phase = "L3" if case in "HFS" and arm != "direct" else "L2"
    count = 96000 if case == "F" else rps * (8 if phase == "L3" else 2)
    return {
        "phase": phase,
        "case": case,
        "arm": arm,
        "block": block,
        "pos": block,
        "start_s": block * 11,
        "rps": rps,
        "cpu": 18.8,
        "p50": 0.51,
        "p95": 0.81,
        "p99": 1.231,
        "idle_pss": 9102,
        "pss": 13152,
        "fds": 57,
        "server_cores": 1.88,
        "origin_cores": 0.95,
        "client_cores": 1.89,
        "ok": count,
        "errors": 0,
        "missed": 0,
        "timeouts": 0,
        "planned": count,
        "started": count,
        "slo": True if case == "F" else None,
        "after_window_ok": 4,
        "after_window_errors": 0,
        "launch_p99": 0.1,
        "service_p99": 1.222,
        "new": 2,
        "first": 2,
        "unused": 0,
        "reused": count - 2,
        "reuse": 100 * (count - 2) / count,
        "new_per_10k": 20000 / count,
        "mib_s": 64,
        "cpu_ms_gib": 14,
        "sockets": 1 if case == "S" else 4,
        "streams": 32 if case == "S" else 8,
        "nginx": [0, 1] if arm == "N" else [],
        "nginx_ok": [0, count],
        "nginx_rps": [0, rps],
        "nginx_cores": [0, 0.998],
        "valid": True,
    }


def ledger(*rows):
    return {
        "products": {
            arm: {
                "version": "0.1",
                "sha256": arm * 64,
                "bytes": 33333,
                "path": "dist/" + arm,
                "source": "source",
            }
            for arm in report.ARMS
        },
        "samples": list(rows),
        "elapsed": {"L1": 15, "L2": 150, "L3": 500},
        "headroom": {},
    }


class Reader(HTMLParser):
    """Independently recover all displayed table cells, for Markdown parity."""

    def __init__(self):
        super().__init__()
        self.rows = []
        self.cell = False
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.rows.append([])
        if tag in ("th", "td"):
            self.cell = True
        if tag in ("script", "img", "link", "iframe"):
            self.scripts.append(tag)

    def handle_endtag(self, tag):
        if tag in ("th", "td"):
            self.cell = False

    def handle_data(self, data):
        if self.cell:
            self.rows[-1].append(data)


class PresentationTests(unittest.TestCase):
    def test_pairs_use_same_blocks_not_ratio_of_medians(self):
        # Absolute medians are 120 and 200. Paired deltas are +20%, +10%, -50%.
        data = ledger(
            *(
                sample("H", arm, i, v)
                for arm, values in [("K", [120, 330, 100]), ("N", [100, 300, 200])]
                for i, v in enumerate(values, 1)
            )
        )
        db = report.Ledger(data)
        self.assertAlmostEqual(report.center(db.changes("H", "K", "N", "rps")), 10)
        md, _ = report.render(data)
        self.assertIn("처리량 차이는 +10.00%", md)
        self.assertIn("추가 개선율은 0.00%", md)
        self.assertIn("방향 반전", md)
        self.assertIn("범위 겹침", md)

    def test_partial_blocks_pgo_absent_and_invalid(self):
        data = ledger(
            *(sample(arm=a) for a in report.BASE),
            sample(block=2),
            dict(sample(arm="N", block=2), valid=False, reason="invalid"),
        )
        del data["products"]["P"]
        db = report.Ledger(data)
        self.assertEqual(db.complete("H", report.BASE), 1)
        self.assertEqual(db.complete("H", report.ARMS), 0)
        self.assertEqual(len(db.pairs("H", "K", "N")), 1)
        self.assertFalse(db.changes("H", "P", "K", "cpu"))
        md, _ = report.render(data)
        self.assertIn("Kubio PGO 미확보", md)
        self.assertIn("invalid", md)

    def test_bad_input(self):
        for rows in [
            [sample(), sample()],
            [dict(sample(), ok=0)],
            [dict(sample(), rps=0)],
            [dict(sample(), cpu=float("nan"))],
            [dict(sample(), phase="L2")],
            [dict(sample("F"), slo=False)],
            [dict(sample("F"), missed=1)],
            [dict(sample("F"), timeouts=2)],
            [dict(sample("F"), ok=1)],
        ]:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                report.Ledger(ledger(*rows))
        data = ledger(sample())
        data["products"]["K"] = data["products"]["P"]
        with self.assertRaisesRegex(ValueError, "hashes"):
            report.Ledger(data)
        self.assertIsNone(report.diff(1, 0))

    def test_quality_boundaries(self):
        row = dict(sample("F"), ok=95904, errors=95, timeouts=1, started=95999, missed=1, p99=10)
        self.assertTrue(report.quality(row))
        self.assertFalse(report.quality(dict(row, p99=10.001)))
        self.assertFalse(report.quality(dict(row, errors=96, ok=95903)))

    def test_failed_f_and_workers(self):
        data = ledger(dict(sample("F"), p99=10.001, slo=False), sample("S", "N"))
        md, _ = report.render(data)
        self.assertIn("품질 기준을 충족한 시료가 없었다", md)
        self.assertIn("| 0.100 | 1.222 | 10.001 |", md)
        self.assertIn("| 0 / 1 | 0 / 800,000 | 0.0 / 100,000.0 | 0.000 / 0.998 |", md)
        data["samples"][1]["nginx_cores"] = [1]
        with self.assertRaisesRegex(ValueError, "worker count"):
            report.render(data)

    def test_headroom_denominator_and_threshold_before_rounding(self):
        data = ledger(sample(rps=119999.99), sample(arm="P", rps=130000), sample(arm="direct", rps=260000))
        data["headroom"]["H"] = 2.00
        md, _ = report.render(data)
        self.assertIn("| H · Kubio | 120,000 | 120,000 | 0/1 |", md)
        self.assertIn("| 2.000 | 충족 |", md)
        data["headroom"]["H"] = 2.2
        with self.assertRaisesRegex(ValueError, "headroom"):
            report.render(data)

    def test_per_block_replication_and_worst(self):
        data = ledger(
            sample("S"),
            dict(sample("S", "P", rps=88000), p99=2.7),
            sample("S", block=2),
            dict(sample("S", "P", 2, rps=91000), p99=3.0),
        )
        md, _ = report.render(data)
        self.assertIn("함께 나타난 블록은 1/2개", md)
        self.assertIn("최저 처리량 변화는 -12.00%", md)
        self.assertIn("최대 p99 배수는 2.437배", md)

    def test_table_consistency_and_offline_integrity(self):
        data = ledger(
            *(
                sample(case, arm, b)
                for case in report.CASES
                for arm in report.ARMS
                for b in range(1, 4 if case in "HFS" else 3)
            )
        )
        data["analysis"] = ["<script>alert(1)</script>"]
        data["environment"] = ["local"]
        data["policy"] = [["TLS", "1.3", "1.3", "1.3", "1.3"]]
        md, web = report.render(data)
        self.assertTrue(report.verify(data, md, web))
        parser = Reader()
        parser.feed(web)
        md_rows = [
            line[2:-2].split(" | ")
            for line in md.splitlines()
            if line.startswith("| ") and not line.startswith("| ---")
        ]
        self.assertEqual(md_rows, parser.rows)
        self.assertEqual(3 * len(data["samples"]), web.count("<b title="))
        self.assertFalse(parser.scripts)
        self.assertNotIn("http://", web)
        self.assertNotIn("https://", web)
        for edits in ((md.replace("100,000", "100,001"), web), (md, web.replace("1.231", "0.123"))):
            with self.assertRaises(ValueError):
                report.verify(data, *edits)


if __name__ == "__main__":
    unittest.main()
