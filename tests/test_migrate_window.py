"""P17 guard and provenance. No input expansion or contact with peers."""

import json
import secrets
import sys
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from migrate.core import analyze
from migrate.counting import compare, render_preview
from migrate.report import RULES, render_text
from test_migrate_counting import CHOICE, PREVIEW
from test_migrate_pools import CHECK, PAIR, body, bundle, handle
from test_migrate_session import MAPPING, REMOVALS, SCHEMA, site

TIMER = "fail_duration 2s"


class FailureWindow(unittest.TestCase):
    def setUp(self):
        self.marker = secrets.token_hex(21)

    def check(self, block, issue=None, *, auth="session", choice=CHOICE):
        report, text = analyze(
            site(block),
            Path("Caddyfile"),
            MAPPING,
            auth_input=auth,
            probe_counting=choice,
        )
        SCHEMA.validate(report)
        self.assertNotIn(self.marker, json.dumps(report) + render_text(report))
        if issue:
            self.assertIsNone(text)
            self.assertEqual(report["selection"]["mode"], "blocked")
            self.assertTrue(
                any(
                    i["code"] == issue
                    and i["remedy"]
                    and min(i["location"][k] for k in ("line", "column")) > 0
                    for i in report["items"]
                ),
                issue,
            )
            return report, None
        self.assertEqual(report["selection"]["mode"], "policy")
        (pool,) = tomllib.loads(text)["upstream"].values()
        return report, pool

    def test_duration_only_distinct_from_omission(self):
        for targets in (PAIR, "127.0.0.1:9101"):
            src = bundle(targets, "fail_duration 5s")
            report, p = self.check(src)
            self.assertFalse(p["passive_health"])
            self.assertTrue(
                "unhealthy_status" not in p
                and "unhealthy_latency_ms" not in p
                and "health_path" not in p
            )
            self.assertEqual(
                (p["fail_duration_ms"], p["max_fails"], p["retries"]), (5000, 1, 0)
            )
            (item,) = [
                i for i in report["items"] if i["code"] == "passive_fail_duration"
            ]
            self.assertEqual(item["feature_ids"], ["P17"])
            self.assertEqual(
                item["location"]["start"], site(src).index("fail_duration")
            )
            self.assertEqual(
                [(r["value"], r["source"]) for r in item["settings"]],
                [(5000, "explicit"), (1, "caddy_default")],
            )
        report, p = self.check(bundle())
        self.assertNotIn("fail_duration_ms", p)
        self.assertIn("수동 제외 끔", render_text(report))

    def test_order_counting_and_trace(self):
        opts = [
            TIMER,
            "max_fails 3",
            "unhealthy_status 503 5xx 503 429",
            "unhealthy_latency 0.125s",
        ]
        self.assertEqual(set(RULES["P17"]["options"]), {s.split()[0] for s in opts})
        for rows in (opts, opts[::-1]):
            src = bundle(
                PAIR,
                "\n".join(
                    [
                        *rows,
                        "health_fails 2",
                        "health_passes 3",
                        CHECK,
                        "lb_policy first",
                    ]
                ),
                "rewrite * /internal/orders\n",
            )
            report, p = self.check(src)
            self.assertEqual(p["unhealthy_status"], ["503", "5xx", "503", "429"])
            self.assertEqual(
                (p["max_fails"], p["unhealthy_latency_ms"], p["fail_duration_ms"]),
                (3, 125, 2000),
            )
            self.assertEqual(p["health_counting"], "caddy_2_11_9")
            self.assertIn("업무 실패 창", render_text(report))
            for key in (
                "unhealthy_status",
                "max_fails",
                "fail_duration_ms",
                "unhealthy_latency_ms",
            ):
                (row,) = [
                    s
                    for i in report["items"]
                    for s in i.get("settings", [])
                    if s["target"].endswith("." + key)
                ]
                self.assertIn(row["target"], render_text(report))
                self.assertEqual((row["source"], row["value"]), ("explicit", p[key]))
            self.check(src, "session_input", auth=None)
            blocked, _ = self.check(src, "probe_passes_semantics", choice=None)
            for row in report, blocked:
                doc = compare(row, None, "up", "FFSSFSSS")
                PREVIEW.validate(doc)
                self.assertEqual(doc["intervals"], [[6, 7]])
                self.assertEqual(doc["window"]["origins"], p["targets"])
                self.assertEqual(doc["window"]["max_fails_source"], "explicit")
                self.assertIn("unhealthy_latency_ms = 125", render_preview(doc))

    def test_range_and_precision(self):
        for value, ms in [("1ms", 1), ("0.001s", 1), ("1.50m", 90000), ("1h", 3600000)]:
            _, p = self.check(
                bundle(
                    PAIR,
                    f"fail_duration {value}\nmax_fails 1024\nunhealthy_latency {value}",
                )
            )
            self.assertEqual(
                (p["fail_duration_ms"], p["unhealthy_latency_ms"], p["max_fails"]),
                (ms, ms, 1024),
            )
        for unit in (
            "",
            "1",
            "0",
            "0s",
            "-1ms",
            "1us",
            "1.000001ms",
            "0.0000001h",
            "3600001ms",
            "1s 1ms",
            "1h1m",
            "9" * 100 + "m",
        ):
            for opt in ("fail_duration ", TIMER + "\nunhealthy_latency "):
                self.check(bundle(PAIR, opt + unit), "passive_duration")
        for n in ("", "1.0", "0", "-1", "1025", "9" * 200, "1 2"):
            self.check(bundle(PAIR, TIMER + "\nmax_fails " + n), "passive_threshold")

    def test_status_and_malformed(self):
        status = TIMER + "\nunhealthy_status "
        allowed = "200 599 2xx 5xx " + "404 " * 12
        _, p = self.check(bundle(PAIR, status + allowed))
        self.assertEqual(p["unhealthy_status"], allowed.split())
        for code in (
            "",
            "1xx",
            "199",
            "600",
            "6xx",
            "500-599",
            "4XX",
            "5",
            "5Xx",
            "50x",
            "00503",
            "50",
            allowed + "401",
            "503 " + self.marker,
        ):
            self.check(bundle(PAIR, status + code), "passive_status")
        for opt in ("max_fails 1", "unhealthy_status 5xx", "unhealthy_latency 50ms"):
            self.check(bundle(PAIR, opt), "passive_window_required")
            self.check(
                bundle(PAIR, f"{TIMER}\n{opt}\n{opt}"), "duplicate_passive_option"
            )
        self.check(bundle(PAIR, TIMER + "\n" + TIMER), "duplicate_passive_option")
        self.check(bundle(PAIR, TIMER + " {\n max_fails 1\n}"), "passive")

    def test_share_and_context(self):
        primary = handle("/only", PAIR, TIMER)
        for first in (True, False):
            second = handle(
                "/next", "127.0.0.1:9201 http://127.0.0.1:9102", TIMER if first else ""
            )
            self.check(
                body(primary, second) if first else body(second, primary),
                "shared_passive",
            )
        public = (
            "handle {\nreverse_proxy 127.0.0.1:9102 {\n"
            + "\n".join(REMOVALS)
            + "\n}\n}"
        )
        self.check(primary + public, "shared_passive")
        for option, issue in (
            ("lb_retries 1", "retry"),
            ("unhealthy_request_count 2", "capacity"),
            ("header_up Cookie " + self.marker, "session_proxy"),
        ):
            self.check(bundle(PAIR, TIMER + "\n" + option), issue)
        self.check(bundle(PAIR + " 127.0.0.1:9191", TIMER), "session_proxy")
        self.check("reverse_proxy " + PAIR + " {\n" + TIMER + "\n}", "passive")
