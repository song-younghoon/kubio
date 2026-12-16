"""A03 proof and fail-closed publication, including the actual zipapp."""

import json
import secrets
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

import jsonschema

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
from migrate.core import analyze
from migrate.counting import compare
from migrate.report import render_text

SCHEMA = jsonschema.Draft202012Validator(
    json.loads((SCRIPTS / "migrate/schema.json").read_text())
)
MAPPING = {"http_listen": "127.0.0.1:18181"}
START = """{
 auto_https off
 servers {
  protocols h1 h2
 }
}
https://gate.test:18443 {
 bind 127.0.0.1
 tls c.pem c.key
"""
USER = "Remote-User>X-Authenticated-User"
GROUPS = "Remote-Groups>X-Authenticated-Groups"
COPY = "copy_headers " + USER + " " + GROUPS
CHALLENGE = "forward_auth 127.0.0.1:9191 {\n uri /verify\n " + COPY + "\n}"
REMOVE = "request_header -Authorization\nrequest_header -Cookie"
PROXY = "reverse_proxy 127.0.0.1:9101"
CHAIN = f"{CHALLENGE}\n{REMOVE}\n{PROXY}"
ROUTE = "route {\n" + CHAIN + "\n}"
REMOVALS = [
    "header_up -" + field
    for field in (
        "Authorization",
        "Cookie",
        "Remote-User",
        "X-Authenticated-User",
        "Remote-Groups",
        "X-Authenticated-Groups",
    )
]
SHARED = (
    """
handle /private/* {
"""
    + ROUTE
    + """
}
handle {
"""
    + PROXY
    + " {\n"
    + "\n".join(REMOVALS)
    + "\n}\n}"
)


def site(body):
    return START + body + "\n}\n"


class Session(unittest.TestCase):
    def setUp(self):
        self.secret = secrets.token_hex(16)

    def inspect(self, source, *, expected=None, choice="session", probe=None):
        report, text = analyze(
            source, Path("Caddyfile"), MAPPING, auth_input=choice, probe_counting=probe
        )
        self.assertTrue(SCHEMA.is_valid(report))
        self.assertFalse(self.secret in json.dumps(report) + render_text(report))
        self.assertEqual(report["coverage"]["nodes"], report["coverage"]["accounted"])
        if expected:
            self.assertIsNone(text, "partial output")
            self.assertEqual("blocked", report["selection"]["mode"])
            self.assertTrue(
                any(
                    i["code"] == expected and i["remedy"] and i["location"]["line"] > 0
                    for i in report["items"]
                ),
                expected,
            )
            return report, None
        self.assertEqual("ready", report["status"])
        self.assertEqual("session", report["selection"]["auth_input"])
        self.assertEqual("policy", report["selection"]["mode"])
        self.assertTrue(text)
        return report, tomllib.loads(text)["site"][0]["route"]

    def test_session_opt_in_and_trace(self):
        source = site(ROUTE)
        for probe in (None, "caddy-2.11.9"):
            denied, _ = self.inspect(
                source, expected="session_input", choice=None, probe=probe
            )
            self.assertIn("--auth-input session", render_text(denied))
            self.assertEqual(compare(denied, None, "up", "FSFF")["status"], "blocked")
            ok, (route,) = self.inspect(source, probe=probe)
            self.assertEqual(self.inspect(source, probe=probe), (ok, [route]))
            self.assertEqual(
                route,
                {
                    "proxy": "http://127.0.0.1:9101",
                    "preserve_host": True,
                    "forward_auth": {
                        "url": "http://127.0.0.1:9191/verify",
                        "strip_credentials": True,
                        "copy_headers": dict(
                            pair.split(">") for pair in (USER, GROUPS)
                        ),
                    },
                },
            )
            (entry,) = [row for row in ok["items"] if "forward_auth" in row]
            self.assertEqual(entry["decision"], "policy")
            self.assertIn("A03", entry["feature_ids"])
            self.assertIn("Remote-User → X-Authenticated-User", render_text(ok))
            self.assertEqual(
                entry["forward_auth"]["copy_headers"],
                route["forward_auth"]["copy_headers"],
            )
            self.assertEqual(
                entry["forward_auth"]["strip_after_approval"],
                ["Authorization", "Cookie"],
            )
            self.assertIn("X-Forwarded-Uri", entry["forward_auth"]["inputs"])
            self.assertTrue(entry["forward_auth"]["limits"])

    def test_roles_canonicalized_and_copied_only_when_configured(self):
        for values, expected in (
            ("", {}),
            ("copy_headers remote-USER", {"Remote-User": "Remote-User"}),
            (
                "copy_headers X-authenticated-User>rEmote-usEr",
                {"X-Authenticated-User": "Remote-User"},
            ),
            (
                "copy_headers {\n Remote-Groups\n remote-user\n}",
                {"Remote-User": "Remote-User", "Remote-Groups": "Remote-Groups"},
            ),
            (
                "copy_headers {\n " + USER + "\n " + GROUPS + "\n}",
                dict(pair.split(">") for pair in (USER, GROUPS)),
            ),
        ):
            source = site(ROUTE.replace(COPY, values))
            report, (route,) = self.inspect(source)
            self.assertEqual(route["forward_auth"].get("copy_headers", {}), expected)
            if "{" in values:
                lines = [
                    r["location"]["line"]
                    for r in report["items"]
                    if "H02" in r["feature_ids"]
                ]
                self.assertEqual(lines, [13, 14, 15])

    def test_public_branch_needs_complete_removal(self):
        for match in ("/p", "/private/*"):
            body = SHARED.replace("/private/*", match)
            for layout in (body, "route {\n" + body + "\n}"):
                report, (private, public) = self.inspect(site(layout))
                self.assertEqual(report["sites"][0]["order"], [match, "*"])
                self.assertEqual(private["proxy"], public["proxy"])
                self.assertTrue(private["path_ascii_case_insensitive"])
                self.assertEqual("path_prefix" in private, match.endswith("/*"))
                self.assertNotIn("forward_auth", public)
                self.assertEqual(
                    public["remove_request_headers"], ["Authorization", "Cookie"]
                )
                (entry,) = [r for r in report["items"] if "forward_auth" in r]
                self.assertEqual(entry["path"], match)
        for bad in (
            *(SHARED.replace(field, "") for field in REMOVALS),
            SHARED.replace(REMOVALS[0], "\n".join(REMOVALS[:2])),
            SHARED.replace(PROXY + " {", PROXY.replace("9101", "9102") + " {"),
            SHARED.replace(
                REMOVALS[0], "header_up X-Authenticated-User " + self.secret
            ),
        ):
            self.inspect(site(bad), expected="session_public")
        self.inspect(
            site(SHARED.replace("handle /private/*", "handle_path /private/*")),
            expected="session_scope",
        )
        self.inspect(
            site(SHARED.replace("/private/*", "/private*")), expected="session_scope"
        )

    def test_reject_ambiguous_mapping_and_secret_fields(self):
        options = [
            "Remote-User X-Authenticated-User",
            "Remote-User REMOTE-USER",
            "Remote-User>Remote-Groups",
            "Remote-User>X-Authenticated-User Remote-Groups>X-Authenticated-User",
            "Remote-User>X-Authenticated-User>Other",
            "Remote_Groups",
            "Remote-Groups",
            "Remote-User>X-Authenticated_User",
            "Remote-User Remote-Groups Foo",
            "",
            "{\n}",
            "{\nRemote-User arbitrary\n}",
            "Remote-User {\nRemote-Groups\n}",
            self.secret,
        ]
        for field in (
            "Authorization",
            "Cookie",
            "Connection",
            "Content-Length",
            "X-Forwarded-For",
            "Host",
            "Transfer-Encoding",
        ):
            options.extend([field + ">Remote-User", "Remote-User>" + field])
        for bad in options:
            self.inspect(
                site(ROUTE.replace(COPY, "copy_headers " + bad)),
                expected="session_copy",
                probe="caddy-2.11.9",
            )

    def test_reject_malformed_chain_without_exposing_values(self):
        for target in (
            "auth:8443",
            "127.0.0.1:9191 127.0.0.1:9192",
            "https://127.0.0.1:8443",
            "127.0.0.1:443",
            "192.0.2.1:9191",
        ):
            self.inspect(
                site(ROUTE.replace("127.0.0.1:9191", target)), expected="session_target"
            )
        for uri in (
            "?s=" + self.secret,
            "/check?token=" + self.secret,
            "/x//y",
            "/a/../b",
            "/x%2fy",
        ):
            self.inspect(site(ROUTE.replace("/verify", uri)), expected="session_uri")
        for token in ("{uri}", "{env." + self.secret + "}"):
            self.inspect(
                site(ROUTE.replace("/verify", token)),
                expected="session_uri",
            )
        for option in (
            "uri /other",
            COPY,
            "header_up Host " + self.secret,
            "transport http {\n tls_insecure_skip_verify\n}",
        ):
            self.inspect(
                site(ROUTE.replace(COPY, COPY + "\n " + option)),
                expected="session_option",
            )
        for variant in (
            "",
            "request_header -Cookie",
            "request_header Authorization " + self.secret,
            REMOVE + "\nrewrite * /other",
            REMOVE + "\n" + CHALLENGE,
        ):
            self.inspect(site(ROUTE.replace(REMOVE, variant)), expected="session_strip")
        for variant in (
            PROXY + " 127.0.0.1:9222",
            PROXY + " {\nheader_up Remote-User " + self.secret + "\n}",
            PROXY.replace("9101", "9191"),
        ):
            self.inspect(site(ROUTE.replace(PROXY, variant)), expected="session_proxy")
        for source in (
            site(CHAIN),
            site("respond hi\n" + ROUTE),
            site(ROUTE) + "https://second.test:18443 {\n respond ok\n}\n",
            site(ROUTE)
            .replace("https://gate", "http://gate")
            .replace(" tls c.pem c.key", ""),
            site(ROUTE.replace(CHAIN, REMOVE + "\n" + CHALLENGE + "\n" + PROXY)),
        ):
            self.inspect(source, expected="session_scope")
        with self.assertRaises(ValueError):
            analyze(site(ROUTE), Path("Caddyfile"), MAPPING, auth_input="all")

    def test_zipapp_selection_and_single_checker_failure(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            for file in ("c.pem", "c.key"):
                (base / file).touch()
            src = base / "Caddyfile"
            src.write_text(site(ROUTE))
            exe = base / "cli"
            subprocess.run(
                [sys.executable, SCRIPTS / "build_migrate.py", "--out", exe], check=True
            )
            out = base / "out.toml"
            checker = base / "checker"
            checker.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
import tomllib
cfg = tomllib.loads(Path(sys.argv[3]).read_text())
assert cfg["site"][0]["route"][0]["forward_auth"]["strip_credentials"]
with Path("calls").open("a") as f:
    f.write("called")
sys.exit(1)
""")
            checker.chmod(0o700)
            cmd = [
                exe,
                "convert",
                src,
                "--http-listen",
                MAPPING["http_listen"],
                "--kubio",
                checker,
                "--out",
                out,
                "--format",
                "json",
            ]

            def call(code, *extra):
                p = subprocess.run(
                    cmd + list(extra),
                    cwd=base,
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                self.assertEqual(p.returncode, code)
                self.assertFalse(self.secret.encode() in p.stdout + p.stderr)
                self.assertFalse(out.exists())
                self.assertFalse(list(base.glob(".kubio-migrate-*")))
                if code == 2:
                    report = json.loads(p.stdout)
                    self.assertTrue(SCHEMA.is_valid(report))
                    self.assertEqual(report["selection"]["mode"], "blocked")
                    return report

            choice = ["--auth-input", "session"]
            self.assertEqual(call(2)["validation"], "not_run")
            call(64, *choice, *choice)
            call(64, "--auth-input", "unknown")
            call(64, "--auth-in", "session")
            self.assertFalse((base / "calls").exists())
            log = base / "report.json"
            self.assertEqual(
                call(2, *choice, "--report", log)["validation_error"], "check_rejected"
            )
            self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
            self.assertEqual((base / "calls").read_text(), "called")
            src.write_text(
                site(ROUTE.replace("/verify", "/verify?token=" + self.secret))
            )
            self.assertEqual(
                call(2, *choice, "--probe-counting", "caddy-2.11.9")["validation"],
                "not_run",
            )
            self.assertEqual((base / "calls").read_text(), "called")
