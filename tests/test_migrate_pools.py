"""M30 offline, including the session profile's failure boundaries."""

import json
import secrets
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from migrate.core import analyze
from migrate.counting import compare
from migrate.report import render_text
from test_migrate_auth import bcrypt
from test_migrate_counting import CHOICE, POLICY, PREVIEW
from test_migrate_session import (
    CHALLENGE,
    MAPPING,
    PROXY,
    REMOVALS,
    REMOVE,
    ROOT,
    ROUTE,
    SCHEMA,
    site,
)

PAIR = "127.0.0.1:9101 127.0.0.1:9102"
FALLBACK = '\nhandle {\n respond "not found" 404\n}'
CHECK = "health_uri /ready\nhealth_interval 250ms\nhealth_timeout 100ms"
ROUND = "lb_policy round_robin"


def bundle(targets=PAIR, options="", rewrite=""):
    dest = "reverse_proxy " + targets
    if options:
        dest += " {\n" + options + "\n}"
    return ROUTE.replace(PROXY, rewrite + dest)


def handle(path, *args):
    return "handle " + path + " {\n" + bundle(*args) + "\n}\n"


def body(*parts):
    return "route {\n" + "".join(parts) + FALLBACK + "\n}"


class ProtectedPools(unittest.TestCase):
    def setUp(self):
        self.marker = secrets.token_hex(20)

    def inspect(self, block, issue=None, *, selected=True, counted=True):
        report, text = analyze(
            site(block),
            Path("Caddyfile"),
            MAPPING,
            auth_input="session" if selected else None,
            probe_counting=CHOICE if counted else None,
        )
        self.assertTrue(SCHEMA.is_valid(report))
        self.assertFalse(self.marker in json.dumps(report) + render_text(report))
        if issue:
            self.assertEqual(report["selection"]["mode"], "blocked")
            self.assertTrue(text is None, "partial configuration")
            failures = [
                item
                for item in report["items"]
                if item["code"] == issue and item["remedy"]
            ]
            self.assertTrue(failures, issue)
            self.assertTrue(
                all(i["location"]["line"] and i["location"]["column"] for i in failures)
            )
            return report, None
        self.assertEqual(report["selection"]["mode"], "policy")
        return report, tomllib.loads(text)

    def test_pool_location_policy_and_host(self):
        for policy, fid in (
            ("", "P08"),
            ("random", "P08"),
            ("round_robin", "P06"),
            ("least_conn", "P07"),
            ("first", "P11"),
        ):
            with self.subTest(policy=policy):
                options = "lb_policy " + policy if policy else ""
                source = bundle(
                    PAIR + " 127.0.0.1:9103", options, "rewrite * /internal/orders\n"
                )
                report, config = self.inspect(source)
                self.inspect(source, "session_input", selected=False)
                (route,) = config["site"][0]["route"]
                key = route["upstream"]
                pool = config["upstream"][key]
                self.assertTrue(route["preserve_host"])
                self.assertNotIn("proxy", route)
                self.assertEqual(route["rewrite"], "/internal/orders")
                self.assertTrue(route["forward_auth"]["strip_credentials"])
                self.assertEqual(pool["balance"], policy or "random")
                self.assertEqual(
                    pool.get("random_ties"), True if policy == "least_conn" else None
                )
                self.assertIs(pool["passive_health"], False)
                self.assertEqual(pool["retries"], 0)
                self.assertFalse(any(k.startswith("health_") for k in pool))
                self.assertEqual(report["probe_pools"], [])
                (row,) = [i["branch"]["pool"] for i in report["items"] if "branch" in i]
                self.assertEqual(row["name"], key)
                self.assertEqual(row["targets"], pool["targets"])
                self.assertEqual(
                    row["balance_source"], "explicit" if policy else "caddy_default"
                )
                (item,) = [i for i in report["items"] if "P17" in i["feature_ids"]]
                self.assertEqual(row["line"], item["location"]["line"])
                self.assertEqual(
                    set(item["feature_ids"]), {"P01", "P03", fid, "P17", "P19"}
                )
                detail = render_text(report)
                for field in ("targets", "passive_health", "retries", "balance"):
                    self.assertIn(f"upstream.{key}.{field}", item["targets"])
                    self.assertIn(f"upstream.{key}.{field}", detail)

    def test_active_checks_and_probe_options(self):
        options = f"""health_headers {{
 X-Probe {self.marker}
}}
health_method HEAD
health_status 204
health_passes 3
health_fails 2
{CHECK}
{ROUND}"""
        source = bundle(PAIR, options)
        report, _ = self.inspect(source, "probe_fails_semantics", counted=False)
        self.assertEqual(compare(report, None, "up", "FFSSFSSS")["intervals"], [[6, 7]])
        report, config = self.inspect(source)
        (name,) = report["selection"]["pools"]
        p = config["upstream"][name]
        self.assertEqual(p["health_interval_ms"], 250)
        self.assertEqual(p["health_timeout_ms"], 100)
        self.assertEqual(p["health_counting"], POLICY)
        self.assertEqual(p["health_status"], "204")
        self.assertEqual(p["health_method"], "HEAD")
        self.assertTrue(p["health_headers"] == {"X-Probe": self.marker})
        self.assertNotIn("request_headers", config["site"][0]["route"][0])
        for targets in (PAIR, "127.0.0.1:9101"):
            report, config = self.inspect(bundle(targets, "health_uri /ready"))
            (p,) = config["upstream"].values()
            self.assertEqual(
                [p["health_interval_ms"], p["health_timeout_ms"]], [30000, 5000]
            )
            self.assertEqual(p["balance"], "random")

    def test_compare_in_zipapp(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "cli"
            subprocess.run(
                [sys.executable, ROOT / "scripts/build_migrate.py", "--out", exe],
                check=True,
            )
            src = Path(tmp) / "Caddyfile"
            src.write_text(site(bundle(PAIR, "health_fails 2\n" + CHECK)))
            cmd = [
                exe,
                "compare",
                src,
                "--http-listen",
                MAPPING["http_listen"],
                "--sequence",
                "FSFF",
                "--initial",
                "up",
                "--format",
                "json",
            ]
            call = subprocess.run(cmd, capture_output=True, check=False)
            self.assertEqual(call.returncode, 2)
            for opts in ([], ["--probe-counting", CHOICE]):
                result = json.loads(
                    subprocess.check_output([*cmd, "--auth-input", "session", *opts])
                )
                PREVIEW.validate(result)
                self.assertEqual(result["intervals"], [[3, 3]])
                self.assertEqual(result["targets"], 2)
            self.assertEqual(set(Path(tmp).iterdir()), {exe, src})

    def test_name_stability_and_independent_pool_expansion(self):
        one = handle("/alpha", PAIR, CHECK)
        two = handle("/beta", PAIR, CHECK)
        other = handle("/third", PAIR)

        def mapping(*items):
            _, config = self.inspect(body(*items))
            routes = config["site"][0]["route"]
            keys = {r["path"]: r["upstream"] for r in routes if "upstream" in r}
            self.assertEqual(len(set(keys.values())), len(items))
            self.assertEqual(len(config["upstream"]), len(items))
            return keys

        initial = mapping(one, two)
        changed = mapping(other, two, one)
        self.assertEqual(initial, mapping(two, one))
        self.assertTrue(initial.items() <= changed.items())
        for edit in (
            one.replace("/verify", "/other"),
            one.replace("9191", "9199"),
            one.replace("reverse_proxy", "rewrite * /before\nreverse_proxy"),
        ):
            self.assertNotEqual(initial["/alpha"], mapping(edit)["/alpha"])

    def test_disjoint_auth_and_basic_sets(self):
        primary = handle("/one", PAIR)
        valid = handle("/two", PAIR, ROUND).replace("9191", "9292")
        self.inspect(body(primary, valid))
        bad = primary.replace("9102", "9292")
        report, _ = self.inspect(body(bad, valid), "session_proxy")
        (fault,) = [i for i in report["items"] if i["code"] == "session_proxy"]
        self.assertEqual(
            fault["location"]["start"], site(body(bad, valid)).index("127.0.0.1:9292")
        )
        basic = handle(
            "/staff",
            "127.0.0.1:9103 127.0.0.1:9104",
            "header_up X-Authenticated-User {http.auth.user.id}\n" + ROUND,
        )
        basic = basic.replace(
            CHALLENGE, "basic_auth {\n " + self.marker + " " + bcrypt() + "\n}"
        )
        self.inspect(body(primary, basic))
        self.inspect(
            body(primary, basic.replace("127.0.0.1:9104", "127.0.0.1:9102")),
            "session_basic",
        )
        self.inspect(
            body(primary, basic.replace("127.0.0.1:9104", "127.0.0.1:9191")),
            "session_proxy",
        )
        self.inspect(body(primary, basic.replace(ROUND, "")), "session_basic")
        self.inspect(
            body(primary, basic.replace(ROUND, CHECK + "\n" + ROUND)), "session_basic"
        )
        self.inspect(
            body(primary, handle("/other", PAIR, "lb_policy least_conn")),
            "shared_least_conn",
        )

    def test_public_and_interleaved_alias_removals(self):
        public = (
            "handle {\nreverse_proxy 127.0.0.1:9102 {\n"
            + "\n".join(reversed(REMOVALS))
            + "\n}\n}"
        )
        source = handle("/only") + public
        self.inspect(source)
        self.inspect(source.replace("9102 {", "9111 {"), "session_public")
        for header in REMOVALS:
            self.inspect(source.replace(header, ""), "session_public")

    def test_malformed_targets(self):
        for tail in (
            "http://127.0.0.1:9101",
            "127.0.0.1:9191",
            "LOCALHOST:9191",
            "127.1:9191",
            "127.00.0.1:9191",
            "2130706433:9191",
            "0x7f000001:9191",
            "0.0.0.0:9191",
            "127.0.0.1:009191",
            "h2c://127.0.0.1:8081",
            "http://" + self.marker + "@api.test:8081",
            "https://api.test:8443",
            "api.test:8100 API.TEST:8100",
            "127.0.0.1:9001-9002",
        ):
            self.inspect(bundle(PAIR + " " + tail), "session_proxy")
        report, _ = self.inspect(bundle(PAIR + " {host}:9001"), "session_proxy")
        self.assertTrue(any("P21" in item["feature_ids"] for item in report["items"]))
        self.inspect(bundle(PAIR + " 127.0.0.1:80", CHECK), "probe_host_port")

    def test_reject_unproved_options_even_with_both_choices(self):
        invalid = {
            "header_up X-Authenticated-User " + self.marker: "session_proxy",
            "header_down Set-Cookie " + self.marker: "session_proxy",
            "header_up Authorization " + self.marker: "session_proxy",
            "header_up Host {upstream_hostport}": "session_proxy",
            "header_up Cookie " + self.marker: "session_proxy",
            "lb_policy random_choose 2": "balance",
            "lb_policy first 2": "balance",
            "lb_policy random\nlb_policy first": "duplicate_option",
            "health_timeout 100ms": "probe_path_required",
            "health_body pattern": "probe_policy",
            CHECK
            + "\nhealth_headers {\n Authorization "
            + self.marker
            + "\n}": "probe_header_name",
            # M31 supports a duration, but this pair also serves /accepted.
            "fail_duration 1s": "shared_passive",
            "unhealthy_request_count 1": "capacity",
            "lb_retries 2": "retry",
            "lb_try_duration 5s": "retry",
            "lb_retry_match {\n method GET\n}": "retry",
            "dynamic a api.test 9101": "upstream",
            "transport http {\n tls_insecure_skip_verify\n}": "tls",
        }
        for options, code in invalid.items():
            self.inspect(
                body(handle("/accepted"), handle("/rejected", PAIR, options)), code
            )
        self.inspect(
            bundle().replace(REMOVE, "request_header -Cookie"), "session_strip"
        )

    def test_per_pool_and_site_boundaries(self):
        batch = " ".join(f"127.0.0.1:{n}" for n in range(10000, 10256))
        self.inspect(bundle(batch))
        self.inspect(bundle(batch + " 127.0.0.1:10256"), "session_proxy")
        branches = [handle(f"/p{i}", batch) for i in range(4)]
        self.inspect(body(*branches))
        self.inspect(body(*branches, handle("/excess")), "limit_targets")
