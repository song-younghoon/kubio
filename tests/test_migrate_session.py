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

    def test_session_second_origin_uses_caddy_default(self):
        # Same input that M29 blocked with session_proxy.
        source = site(ROUTE.replace(PROXY, PROXY + " 127.0.0.1:9222"))
        report, (route,) = self.inspect(source)
        (pool,) = [i["branch"]["pool"] for i in report["items"] if "branch" in i]
        self.assertEqual(route["upstream"], pool["name"])
        self.assertEqual(
            pool["targets"], ["http://127.0.0.1:9101", "http://127.0.0.1:9222"]
        )
        self.assertEqual(pool["balance"], "random")
        self.assertEqual(pool["balance_source"], "caddy_default")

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
        _, (route, _) = self.inspect(
            site(SHARED.replace("handle /private/*", "handle_path /private/*"))
        )
        self.assertTrue(route["rewrite_before_auth"] and route["strip_prefix"])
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
            REMOVE + "\nrespond denied 403",
            REMOVE + "\n" + CHALLENGE,
        ):
            self.inspect(site(ROUTE.replace(REMOVE, variant)), expected="session_strip")
        for variant in (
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

    def test_session_fixed_rewrite_phases(self):
        fixed = "x=1&x=%2b&empty=&x=plus+value&ticket=" + self.secret
        for before in (True, False):
            for suffix, action in [
                ("", "preserve"),
                ("?", "clear"),
                ("?" + fixed, "replace"),
            ]:
                target = "/private/new" + suffix
                change = "rewrite * " + target + "\n"
                anchor = CHALLENGE if before else PROXY
                original = site(ROUTE.replace(anchor, change + anchor))
                report, (out,) = self.inspect(original)
                self.assertEqual(out["rewrite"], "/private/new")
                self.assertEqual(out.get("rewrite_before_auth", False), before)
                self.assertTrue(
                    out.get("rewrite_query") == (suffix[1:] if suffix else None)
                )
                (branch,) = [i["branch"] for i in report["items"] if "branch" in i]
                self.assertEqual(
                    branch["transform"], "before_auth" if before else "after_auth"
                )
                self.assertEqual(branch["query_action"], action)
                self.assertEqual(branch["verify"], "/verify")
                self.assertEqual(branch["origin"], "http://127.0.0.1:9101")
                self.assertIn("X-Forwarded-Uri", render_text(report))
                (edit,) = [i for i in report["items"] if "U03" in i["feature_ids"]]
                self.assertEqual(
                    edit["location"]["line"],
                    original[: original.index("rewrite")].count("\n") + 1,
                )
                self.assertEqual(
                    "site[0].route[0].rewrite_query" in edit["targets"], bool(suffix)
                )
                self.inspect(
                    original,
                    expected="session_input",
                    choice=None,
                    probe="caddy-2.11.9",
                )

    def test_session_rewrite_requires_one_static_change(self):
        for op in (
            "rewrite * /x?q=%A",
            "rewrite * /x?q=a&&b=c",
            "rewrite * /x?q=",
            "rewrite * /x#fragment",
            "rewrite * /x?=empty",
            "rewrite * /x?q=one=two",
            "rewrite * /x?a={query}",
            "rewrite * /x?a=one\nrewrite * /y",
            "rewrite /x /y",
            "rewrite * /../x",
            "rewrite * /f%2F",
            "rewrite * /in {\n}",
            "uri strip_prefix /private",
        ):
            self.inspect(
                site(ROUTE.replace(PROXY, op + "\n" + PROXY)),
                expected="session_rewrite",
            )
        for anchor, change in [
            (REMOVE, "rewrite * /other\n" + REMOVE),
            (PROXY, PROXY + "\nrewrite * /other"),
        ]:
            self.inspect(
                site(ROUTE.replace(anchor, change)), expected="session_rewrite"
            )
        wrong = site(ROUTE.replace(CHALLENGE, "request_header -Cookie\n" + CHALLENGE))
        result, _ = self.inspect(wrong, expected="session_scope")
        row = next(i for i in result["items"] if i["code"] == "session_scope")
        self.assertEqual(row["location"]["start"], wrong.index("request_header"))

    def test_session_order_and_explicitly_shadowed_routes(self):
        wide = "handle /api/* {\n" + ROUTE + "\n}\n"
        specific = wide.replace("/api/*", "/api/admin/*").replace("9101", "9102")
        fallback = 'handle {\nrespond "not found" 404\n}'
        for outer in (True, False):
            for broad_first in (True, False):
                rows = (wide + specific if broad_first else specific + wide) + fallback
                source = site("route {\n" + rows + "\n}" if outer else rows)
                report, routes = self.inspect(source)
                shadows = outer and broad_first
                self.assertEqual(
                    report["sites"][0]["order"],
                    (
                        ["/api/*", "/api/admin/*"]
                        if shadows
                        else ["/api/admin/*", "/api/*"]
                    )
                    + ["*"],
                )
                self.assertEqual(
                    routes[0]["proxy"],
                    "http://127.0.0.1:" + ("9101" if shadows else "9102"),
                )
                self.assertTrue(routes[1]["descendants_only"])
                self.assertEqual(
                    routes[2], {"respond": {"status": 404, "body": "not found"}}
                )
                branches = sorted(
                    (i["branch"] for i in report["items"] if "branch" in i),
                    key=lambda b: b["rank"],
                )
                self.assertEqual([b["rank"] for b in branches], [1, 2, 3])
                self.assertEqual(branches[0]["order"], "route" if outer else "default")
                self.assertEqual(branches[1]["shadowed_by"], 1 if shadows else None)
                self.assertEqual(branches[2]["status"], 404)
                self.assertEqual(branches[2]["auth"], "public")
        for layout, code in [
            (wide, "missing_fallback"),
            (wide + fallback + "\n" + fallback, "duplicate_fallback"),
            (fallback + "\n" + wide, "unreachable_conflict"),
            (wide + wide.replace("/api", "/API") + fallback, "duplicate_branch"),
            (
                wide + "handle /api/item {\nrespond hidden 200\n}\n" + fallback,
                "session_shadow",
            ),
            (wide.replace(ROUTE, CHAIN) + fallback, "incomplete_branch"),
        ]:
            self.inspect(site("route {\n" + layout + "\n}"), expected=code)

    def test_session_caddy_adapter_nested_sort(self):
        import shutil

        caddy = shutil.which("caddy")
        if not caddy or not subprocess.check_output(
            [caddy, "version"], timeout=4
        ).startswith(b"v2.11.9 "):
            self.skipTest("offline Caddy adapter 2.11.9 unavailable")

        def handlers(value):
            if isinstance(value, list):
                for item in value:
                    yield from handlers(item)
            elif isinstance(value, dict):
                op = value.get("handler")
                if op == "rewrite":
                    yield "rewrite"
                elif op == "reverse_proxy":
                    yield "auth" if "rewrite" in value else "app"
                    return
                elif op == "headers":
                    yield from value["request"]["delete"]
                    return
                for item in value.values():
                    yield from handlers(item)

        for chain, expected in (
            (CHAIN, ["rewrite", "auth", "Authorization", "Cookie", "app"]),
            (ROUTE, ["auth", "Authorization", "Cookie", "rewrite", "app"]),
        ):
            body = chain.replace(PROXY, "rewrite * /public\n" + PROXY)
            src = site(
                "route {\nhandle /p {\n" + body + "\n}\nhandle {\nrespond no 404\n}\n}"
            )
            raw = subprocess.run(
                [caddy, "adapt", "--adapter", "caddyfile", "--config", "-"],
                input=src.encode(),
                capture_output=True,
                timeout=5,
                check=True,
            )
            self.assertEqual(list(handlers(json.loads(raw.stdout))), expected)
            self.inspect(src, expected="incomplete_branch" if chain == CHAIN else None)

    def test_session_prefix_removal_keeps_its_phase(self):
        strip = "uri strip_prefix /private\n"
        replaced = SHARED.replace(PROXY + "\n", strip + PROXY + "\n", 1)
        first = SHARED.replace("handle /private/*", "handle_path /private/*")
        for body, before in [(first, True), (replaced, False)]:
            report, (protected, _) = self.inspect(site(body))
            self.assertEqual(protected["path_prefix"], "/private")
            self.assertTrue(protected["strip_prefix"] and protected["descendants_only"])
            self.assertEqual(protected.get("rewrite_before_auth", False), before)
            self.assertIn(
                "R04" if before else "U04",
                {fid for i in report["items"] for fid in i["feature_ids"]},
            )
        self.inspect(
            site(replaced.replace("/private\n", "/other\n")), expected="session_rewrite"
        )
        self.inspect(
            site(first.replace(PROXY + "\n", strip + PROXY + "\n", 1)),
            expected="session_rewrite",
        )

    def test_session_named_intersection(self):
        spec = (
            "@allowed {\n path /private/*\n method POST\n header X-Plan "
            + self.secret
            + "\n query view="
            + self.secret
            + "\n}\n"
        )
        src = site(spec + SHARED.replace("/private/*", "@allowed"))
        report, (route, _) = self.inspect(src)
        self.assertTrue(
            route["query"] == {"view": self.secret} and route["strict_query"]
        )
        self.assertTrue(route["headers"] == {"X-Plan": self.secret})
        self.assertEqual(route["method"], "POST")
        self.assertEqual(route["path_prefix"], "/private")
        self.assertTrue(
            {"M03", "M04", "M06", "M07", "M08", "M09"}
            <= {fid for item in report["items"] for fid in item["feature_ids"]}
        )
        branch = next(i["branch"] for i in report["items"] if "branch" in i)
        self.assertTrue(branch["query"] and branch["header"])
        self.assertEqual(branch["matcher_line"], 10)
        for header in ["X-Forwarded-Uri", "X-Authenticated-Groups", "Connection"]:
            self.inspect(src.replace("X-Plan", header), expected="session_match_header")
        self.inspect(src.replace(" path /private/*\n", ""), expected="match")

    def test_session_mixed_basic_single_expansion(self):
        from test_migrate_auth import bcrypt

        prefix = "handle /staff/* {\nroute {\nbasic_auth bcrypt staff {\n"
        accounts = "".join(f"{self.secret}{i} {bcrypt()}\n" for i in range(256))
        suffix = (
            "}\n"
            + REMOVE
            + "\nreverse_proxy 127.0.0.1:9102 {\n header_up X-Authenticated-User {http.auth.user.id}\n}\n}\n}\n"
        )
        source = site(prefix + accounts + suffix + SHARED)
        report, routes = self.inspect(source)
        (basic,) = [r for r in routes if "basic_auth" in r]
        self.assertEqual(len(basic["basic_auth"]["users"]), 256)
        self.assertNotIn("forward_auth", basic)
        self.assertEqual(basic["remove_request_headers"], ["Cookie"])
        self.assertEqual(basic["basic_auth"]["user_header"], "X-Authenticated-User")
        (counts,) = [i["expansion"] for i in report["items"] if "expansion" in i]
        self.assertEqual(
            counts,
            {
                "accounts": 256,
                "expanded_accounts": 256,
                "routes": 3,
                "branches": 3,
                "matchers": 0,
            },
        )
        self.inspect(
            site(prefix + accounts + "extra " + bcrypt() + "\n" + suffix + SHARED),
            expected="auth_count",
        )
        self.inspect(
            source.replace("127.0.0.1:9102", "127.0.0.1:9101"), expected="session_basic"
        )
        self.inspect(
            source.replace("request_header -Cookie", "", 1), expected="session_basic"
        )
        self.inspect(
            source.replace("127.0.0.1:9102", "127.0.0.1:9191"), expected="session_proxy"
        )

    def test_session_not_expanded_past_route_limit(self):
        extra = "".join(f"handle /p{i} {{\nrespond ok 200\n}}\n" for i in range(254))
        source = site(extra + SHARED)
        _, routes = self.inspect(source)
        self.assertEqual(len(routes), 256)
        self.inspect(
            site("handle /overflow {\nrespond ok 200\n}\n" + extra + SHARED),
            expected="limit_routes",
        )
