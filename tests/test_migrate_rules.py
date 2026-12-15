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
        for name, stage in (("sites", "unsupported"), ("streams", "mapping_required")):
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
                ["probe_deadline" if name == "sites" else "http_listener"],
            )
            self.assertEqual(report, analyze(source, SOURCE, {})[0])

    def test_probe_deadline_not_general_timeout(self):
        source = fixture("sites")
        report, _ = self.compile(source, "unsupported", root="/srv/static")
        blocks = [i for i in report["items"] if i["decision"] == "unsupported"]
        self.assertEqual(len(blocks), 1)
        b = blocks[0]
        self.assertEqual((b["path"], b["feature_ids"]), ("/pool", ["P16"]))
        self.assertEqual(
            source[b["location"]["start"] : b["location"]["end"]],
            "health_timeout 500ms",
        )
        self.assertEqual(
            [s["status"] for s in report["sites"]], ["ready", "unsupported", "ready"]
        )
        source = "\n".join(x for x in source.splitlines() if "health_timeout" not in x)
        _, out = self.compile(source, root="/srv/static")
        pool = next(iter(out["upstream"].values()))
        self.assertEqual(pool["health_interval_ms"], 50)
        self.assertNotIn("header_timeout_ms", pool)
        self.assertEqual(out["site"][0]["route"][-1]["files"]["root"], "/srv/static")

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
