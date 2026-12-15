"""Offline routing and policy tests. No Caddy, Kubio, or hand-written TOML inputs."""

import copy
import json
import secrets
import sys
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

import jsonschema

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import migrate_rules
from migrate.core import analyze
from migrate.parser import parse, walk
from migrate.report import RULES, render_text

SCHEMA = json.loads((ROOT / "scripts/migrate/schema.json").read_text())
VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)
SOURCE = ROOT / "examples/m23/Caddyfile"
BASE = """http://demo.test:9080 {
    bind 127.0.0.1
"""


def fixture(name):
    text = (ROOT / f"examples/m22/{name}/Caddyfile.in").read_text()
    for i, k in enumerate(["A", "B", "PORT", "TLS", "RPC", "WEB", "ADMIN", "VERSION"]):
        text = text.replace("@" + k + "@", str(19000 + i))
    return text


def site(body):
    return BASE + body + "\n}\n"


def single_proxy(options):
    return site("reverse_proxy 127.0.0.1:9175 {\n" + options + "\n}")


class Rules(unittest.TestCase):
    def compile(self, source, state="ready", **options):
        report, text = analyze(source, SOURCE, options)
        VALIDATOR.validate(report)
        self.assertEqual(report["status"], state)
        self.assertEqual(text is not None, state == "ready")
        return report, tomllib.loads(text) if text else None

    def test_reference_ids(self):
        matrix = json.loads(migrate_rules.MATRIX.read_bytes())
        adapter = json.loads(migrate_rules.ADAPTER.read_bytes())
        self.assertEqual(migrate_rules.generate(matrix, adapter), RULES)
        for field in ("case_ids", "adapter_ids", "id"):
            changed = copy.deepcopy(matrix)
            changed["features"][0][field] = ["missing"] if field != "id" else "S02"
            with self.assertRaises(ValueError):
                migrate_rules.generate(changed, adapter)
        VALIDATOR.check_schema(SCHEMA)

    def test_both_templates_coverage(self):
        for name, stage in (("sites", "ready"), ("streams", "mapping_required")):
            source = fixture(name)
            report, _ = self.compile(source, stage)
            nodes = list(walk(parse(source)))
            self.assertEqual(
                [n.location() for n in nodes], [r["location"] for r in report["items"]]
            )
            cov = report["coverage"]
            self.assertEqual(cov["accounted"], len(nodes))
            self.assertEqual(cov["tokens"], cov["accounted_tokens"])
            self.assertTrue(all(i["feature_ids"] for i in report["items"]))
            self.assertEqual(
                [i["code"] for i in report["items"] if i["decision"] == stage],
                [] if name == "sites" else ["http_listener"],
            )
            self.assertEqual(report, analyze(source, SOURCE, {})[0])

    def test_probe_deadline_not_general_timeout(self):
        source = fixture("sites")
        report, out = self.compile(source, root="/srv/static")
        self.assertEqual(report["file"], "Caddyfile")
        self.assertEqual([s["status"] for s in report["sites"]], ["ready"] * 3)
        pool = out["upstream"]["pool_1"]
        for line, directive, field, value, fid in (
            (87, "health_uri /health", "health_path", "/health", "P15"),
            (88, "health_interval 50ms", "health_interval_ms", 50, "P15"),
            (89, "health_timeout 500ms", "health_timeout_ms", 500, "P16"),
        ):
            key = "upstream.pool_1." + field
            (item,) = [i for i in report["items"] if key in i["targets"]]
            loc = item["location"]
            self.assertEqual((loc["line"], loc["column"]), (line, 4))
            self.assertEqual(source[loc["start"] : loc["end"]], directive)
            self.assertEqual((item["site"], item["path"]), ("rules.test", "/pool"))
            self.assertEqual(item["feature_ids"], [fid])
            self.assertEqual(
                item["settings"],
                [{"target": key, "value": value, "source": "explicit"}],
            )
            self.assertEqual(pool[field], value)
            self.assertIn(f"{key} = {value} (명시값)", render_text(report))
        self.assertNotIn("header_timeout_ms", pool)
        self.assertEqual(out["site"][0]["route"][-1]["files"]["root"], "/srv/static")

    def test_active_check_defaults_are_explicit_and_local(self):
        source = single_proxy("health_uri /alive")
        report, config = self.compile(source)
        route = config["site"][0]["route"][0]
        pool = config["upstream"][route["upstream"]]
        (item,) = [i for i in report["items"] if i["code"] == "probe_path"]
        self.assertEqual(item["feature_ids"], ["P15", "P16"])
        _, toml = analyze(source, SOURCE, {})
        for name, value in (("health_timeout", 5000), ("health_interval", 30000)):
            target = "upstream.pool_1." + name + "_ms"
            self.assertEqual(pool[name + "_ms"], value)
            self.assertIn(
                {"target": target, "value": value, "source": "caddy_default"},
                item["settings"],
            )
            self.assertIn(
                f"{target} = {value} (Caddy 2.11.9 기본값)", render_text(report)
            )
            self.assertIn(f"{name}_ms = {value}  # Caddy 2.11.9 default ({name})", toml)
        report, config = self.compile(site("reverse_proxy 127.0.0.1:9175"))
        self.assertNotIn("upstream", config)
        self.assertFalse(any("settings" in i for i in report["items"]))

    def test_probe_timeout_units_range_and_directive_order(self):
        for duration, value in (
            ("1ms", 1),
            ("0.001s", 1),
            ("0.50s", 500),
            ("1.25s", 1250),
            ("5000ms", 5000),
            ("1m", 60000),
            ("1h", 3600000),
            ("3600000ms", 3600000),
        ):
            with self.subTest(duration=duration):
                opts = [
                    "health_uri /ready",
                    "health_interval 0.05s",
                    f"health_timeout {duration}",
                ]
                source = single_proxy("\n".join(opts))
                report, config = self.compile(source)
                self.assertEqual(
                    config["upstream"]["pool_1"]["health_timeout_ms"], value
                )
                (timer,) = [i for i in report["items"] if i["code"] == "probe_timeout"]
                self.assertEqual(timer["settings"][0]["source"], "explicit")
                self.assertNotIn("Caddy 2.11.9 default", analyze(source, SOURCE, {})[1])
                reversed_opts = single_proxy("\n".join(reversed(opts)))
                _, other = self.compile(reversed_opts)
                self.assertEqual(other, config)
                self.assertEqual(
                    analyze(source, SOURCE, {})[1],
                    analyze(reversed_opts, SOURCE, {})[1],
                )

    def test_probe_invalid_duration_never_rounded(self):
        for bad in (
            "0",
            "0ms",
            "-1ms",
            "3600001ms",
            "1.000001h",
            "2h",
            "18446744073709551616ms",
            "0.1ms",
            "0.000999s",
            "1e2ms",
            "1.5",
            "500",
            "1m2s",
            "1us",
            "500MS",
            "5s 1m",
            "",
        ):
            with self.subTest(duration=bad):
                source = single_proxy(f"health_timeout {bad}\nhealth_uri /ready")
                report, _ = self.compile(source, "unsupported")
                (item,) = [i for i in report["items"] if i["code"] == "probe_duration"]
                self.assertEqual(item["feature_ids"], ["P16"])
                self.assertEqual(item["location"]["line"], 4)
                self.assertIn("ms", item["remedy"])
                self.assertNotIn(
                    "caddy_default",
                    str([i for i in report["items"] if "P16" in i["feature_ids"]]),
                )

    def test_probe_context_and_unsupported_policies(self):
        for source, code in (
            (SOURCE.with_name("Caddyfile.blocked").read_text(), "probe_path_required"),
            (site("health_timeout 500ms\nrespond ok"), "probe_context"),
            (
                single_proxy("health_uri /ready\nhealth_timeout 500ms {\n extra\n}"),
                "probe_context",
            ),
            (
                single_proxy("health_timeout 1s\nhealth_uri /h\nhealth_timeout 2s"),
                "duplicate_probe_option",
            ),
            (single_proxy("health_uri /h").replace(":9175", ":80"), "probe_host_port"),
            (single_proxy("health_uri /h\nhealth_body ping"), "probe_policy"),
            (single_proxy("health_uri /h\nhealth_follow_redirects"), "probe_policy"),
            (
                single_proxy("health_uri /h\nhealth_headers {\n X-Auth test\n}"),
                "probe_policy",
            ),
            (
                single_proxy("health_uri /h\nhealth_timeout 500ms\nunknown_plugin"),
                "unknown_directive",
            ),
            (
                single_proxy("health_uri /h\nhealth_timeout 500ms").replace(
                    "reverse_proxy ", "reverse_proxy h2c://"
                ),
                "probe_context",
            ),
            (
                single_proxy("health_uri /h?token=abc\nhealth_timeout 500ms"),
                "invalid_probe_path",
            ),
        ):
            with self.subTest(code=code):
                report, _ = self.compile(source, "unsupported")
                self.assertIn(code, [i["code"] for i in report["items"]])
                self.assertNotIn("token=abc", json.dumps(report))
        report, _ = self.compile(
            fixture("sites").replace("health_uri /health", ""), "unsupported"
        )
        self.assertEqual(
            [s["status"] for s in report["sites"]], ["ready", "unsupported", "ready"]
        )
        self.assertTrue(
            any(
                i["code"] == "probe_path_required" and i["feature_ids"] == ["P16"]
                for i in report["items"]
            )
        )

    def test_pools_with_shared_origin_have_independent_timers(self):
        report, out = self.compile(
            site("""reverse_proxy /fast 127.0.0.1:9175 {
 health_timeout 500ms
 health_uri /ready
}
reverse_proxy 127.0.0.1:9175 {
 health_uri /ready
}""")
        )
        first, second = out["site"][0]["route"]
        self.assertNotEqual(first["upstream"], second["upstream"])
        for route, expected in ((first, 500), (second, 5000)):
            pool = out["upstream"][route["upstream"]]
            self.assertEqual(pool["health_timeout_ms"], expected)
            key = f"upstream.{route['upstream']}.health_timeout_ms"
            (row,) = [i for i in report["items"] if key in i["targets"]]
            self.assertEqual(row["path"], route.get("path", "*"))

    def test_auth_and_redaction(self):
        source = fixture("streams")
        user = "account-" + secrets.token_hex(5)
        source = source.replace("reader ", user + " ")
        report, config = self.compile(
            source, http_listen="127.0.0.1:8128", cert="/local/cert", key="/local/key"
        )
        original = next(i.split()[1] for i in source.splitlines() if user in i)
        for key in (original, user, "/local/key"):
            self.assertNotIn(key, json.dumps(report) + render_text(report))
        for route in config["site"][0]["route"]:
            self.assertTrue(route["basic_auth"] == {"user": user, "hash": original})
            self.assertTrue(route["request_headers"])
        self.assertEqual(len(config["site"][0]["route"]), 2)
        self.assertEqual(config["server"]["limits"]["grace_s"], 4)
        self.assertFalse(config["server"]["http3"])

    def test_tls_and_auth_policy_cannot_be_weakened(self):
        source = fixture("streams")
        for old, new in (
            ("m=8192", "m=8191"),
            ("t=1,p=1", "t=11,p=1"),
            ("argon2id kubio", "argon2id changed"),
            ("request_header -Authorization", ""),
            ("h1 h2", "h1"),
            ("stream_close_delay 4s", "stream_close_delay 3s"),
            ("auto_https off", "auto_https disable_certs"),
            ("header_up Host {upstream_hostport}", "header_up Authorization hidden"),
        ):
            self.assertIn(old, source)
            self.compile(
                source.replace(old, new), "unsupported", http_listen="127.0.0.1:8234"
            )
        for addr in ("0.0.0.0:8080", "[::]:81", "127.0.0.1:19003"):
            self.compile(source, "unsupported", http_listen=addr)
        self.compile(
            source, "unsupported", http_listen="127.0.0.1:8234", cert="/new/only"
        )

    def test_unsupported_does_not_read_other_files(self):
        with patch.object(Path, "open", side_effect=AssertionError):
            for body in (
                "import private/*",
                "respond ok\n# {$VAR}",
                "respond {env.SECRET}",
                "reverse_proxy 127.0.0.1:99 {\n bogus x\n}",
                "reverse_proxy {\n dynamic srv x\n}",
            ):
                report, text = analyze(site(body), SOURCE, {})
                self.assertEqual(report["status"], "unsupported")
                self.assertIsNone(text)

    def test_default_and_literal_order(self):
        for directive, first in (("handle", "redirect"), ("route", "respond")):
            report, config = self.compile(
                site(directive + ' {\nrespond "first" 200\nredir * /next 307\n}')
            )
            self.assertIn(first, config["site"][0]["route"][0])
            self.assertEqual(
                sum(i["decision"] == "shadowed" for i in report["items"]), 1
            )

    def test_exact_before_prefix_and_fallback(self):
        _, config = self.compile(
            site("""handle {
 respond catch
}
handle /doc/* {
 respond prefix
}
handle /doc/a {
 respond specific
}""")
        )
        routes = config["site"][0]["route"]
        self.assertEqual(routes[0]["path"], "/doc/a")
        self.assertTrue(routes[1]["descendants_only"])
        self.assertEqual(routes[2]["respond"]["body"], "catch")

    def test_wildcard_lexical_tie_before_exact(self):
        _, cfg = self.compile(
            site("respond /a/ exact\nrespond /A/* prefix\nrespond other")
        )
        self.assertEqual(cfg["site"][0]["route"][0]["path_prefix"], "/A")

    def test_wildcard_tls_conflict(self):
        self.compile(
            fixture("streams").replace("bind 127.0.0.1", "bind 0.0.0.0"),
            "unsupported",
            http_listen="127.0.0.1:19003",
        )

    def test_authentication_boundaries(self):
        for line, code in (
            ("header {\n+Link test\n}", "challenge_headers"),
            ("redir /public /welcome 307", "mixed_authentication"),
        ):
            source = fixture("streams").replace("route {", line + "\nroute {")
            report, _ = self.compile(
                source, "unsupported", http_listen="127.0.0.1:8100"
            )
            self.assertIn(code, {part["code"] for part in report["items"]})

    def test_conflicting_ports(self):
        self.compile(site("respond home").replace(":9080", ":443"), "invalid")
        for scheme in ("http", "h2c"):
            self.compile(site(f"reverse_proxy {scheme}://127.0.0.1:443"), "unsupported")

    def test_invalidated_condition(self):
        for action in ("X-Mode blue", "-x-mode"):
            report, _ = self.compile(
                site(
                    """@pick {
 header X-Mode blue
}
request_header """
                    + action
                    + """
handle @pick {
 reverse_proxy 127.0.0.1:7001
}
handle {
 reverse_proxy 127.0.0.1:7002
}"""
                ),
                "unsupported",
            )
            self.assertIn("match_after_edit", [i["code"] for i in report["items"]])

    def test_unsupported_conditions_and_options(self):
        for body, feature in (
            ("@q path_regexp /a", "M16"),
            ("@q expression true", "M13"),
            ("reverse_proxy {\n dynamic srv foo\n}", "P20"),
            (
                "reverse_proxy https://example.test:443 {\n transport http {\n tls_insecure_skip_verify\n }\n}",
                "T02",
            ),
            ("import foo", "S06"),
            ("respond {env.secret}", "S10"),
        ):
            report, _ = self.compile(site(body), "unsupported")
            self.assertTrue(any(feature in i["feature_ids"] for i in report["items"]))

    def test_preserve_literals(self):
        body = 'a="b" # keep'
        _, out = self.compile(site("respond `" + body + "` 200"))
        self.assertEqual(out["site"][0]["route"][0]["respond"]["body"], body)

    def test_mapping_scope(self):
        self.compile(site("file_server"), "mapping_required")
        self.compile(site("file_server"), root="/srv/site")
        self.compile(site("respond home"), "unsupported", root="/unused")
        self.compile(
            site("root * ./one\nfile_server")
            + site("root * ./two\nfile_server").replace("demo.test", "more.test"),
            "unsupported",
            root="/mixed",
        )

    def test_unknown_and_incomplete_paths(self):
        for body in (
            "respond /only ok",
            "route {\n respond /a first\n}",
            "handle /a/* {\n respond fine\n}",
            "respond /../a no\nrespond yes",
            "handle_path /a* {\nrespond nope\n}",
        ):
            self.compile(site(body), "unsupported")

    def test_unmatched_toml_injection_and_syntax(self):
        self.compile(site('respond "unterminated'), "invalid")
        self.compile(site("respond response 700"), "invalid")
        self.compile(site("bind 127.0.0.2\nrespond ok"), "invalid")


if __name__ == "__main__":
    unittest.main()
