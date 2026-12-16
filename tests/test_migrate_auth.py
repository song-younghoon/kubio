"""Offline authentication-policy tests. Fixtures are synthetic format samples only."""

import base64
import json
import secrets
import sys
import tomllib
import unittest
from pathlib import Path

import jsonschema

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from migrate.core import analyze
from migrate.report import render_text

SCHEMA = jsonschema.Draft202012Validator(
    json.loads((ROOT / "scripts/migrate/schema.json").read_text())
)
MAPPING = {"http_listen": "127.0.0.1:17882"}
ID = "X-Authenticated-User"
SEND_ID = "header_up " + ID + " {http.auth.user.id}"
REMOVE_ID = "header_up -" + ID
STRIP = "request_header -Authorization"
PUBLIC = (
    "reverse_proxy 127.0.0.1:9191 {\n header_up -Authorization\n " + REMOVE_ID + "\n}"
)
ORIGIN = "reverse_proxy 127.0.0.1:9191"
GLOBAL = """{
    auto_https off
    servers {
        protocols h1 h2
    }
}
"""


def site(body, host="app.test", matcher=""):
    return (
        "https://"
        + host
        + ":18443 {\n bind 127.0.0.1\n tls c.pem c.key\n"
        + matcher
        + " route {\n"
        + body
        + "\n }\n}\n"
    )


def bcrypt():
    # Canonical unused bits (not a credential and never used for login).
    return "$2a$10$" + secrets.token_hex(11)[:-1] + "u" + secrets.token_hex(15) + "a"


def argon():
    def field(n):
        return base64.b64encode(secrets.token_bytes(n)).decode().rstrip("=")

    return "$argon2id$v=19$m=8192,t=1,p=1$" + field(16) + "$" + field(32)


class MigrationAuth(unittest.TestCase):
    def setUp(self):
        self.user = "u" + secrets.token_hex(9)
        self.b = bcrypt()
        self.a = argon()
        self.realm = "Private " + secrets.token_hex(7)
        self.private = [self.user, self.user.upper(), self.b, self.a, self.realm]

    def auth(self, algo="", rows=None):
        if rows is None:
            rows = [
                self.user + " " + (self.a if algo.startswith("argon2id") else self.b)
            ]
        return "basic_auth " + algo + " {\n" + "\n".join(rows) + "\n}\n" + STRIP + "\n"

    def proxy(self, header=SEND_ID):
        return ORIGIN + " {\n" + header + "\n}"

    def inspect(self, body, *, expected=None, second="", matcher="", **kwargs):
        source = GLOBAL + site(body, matcher=matcher) + second
        report, text = analyze(source, Path("Caddyfile"), MAPPING, **kwargs)
        self.assertTrue(SCHEMA.is_valid(report), "schema mismatch")
        printable = json.dumps(report) + render_text(report)
        self.assertFalse(
            any(secret in printable for secret in self.private),
            "credential or realm in report",
        )
        if expected:
            self.assertTrue(text is None, "unsafe publication")
            self.assertIn(
                expected,
                {
                    r["code"]
                    for r in report["items"]
                    if r["decision"] in ("invalid", "unsupported")
                },
            )
            return report, None
        self.assertEqual(report["status"], "ready")
        self.assertTrue(text is not None)
        routes = tomllib.loads(text)["site"][0]["route"]
        return report, routes

    def test_defaults_and_scope(self):
        body = self.auth() + self.proxy()
        report, routes = self.inspect(body)
        policy = routes[0]["basic_auth"]
        self.assertTrue(policy["users"] == [{"user": self.user, "hash": self.b}])
        self.assertEqual(policy["realm"], "restricted")
        self.assertEqual(policy["algorithm"], "bcrypt")
        self.assertEqual(policy["user_header"], ID)
        (item,) = [r for r in report["items"] if "auth" in r]
        self.assertEqual(
            item["auth"],
            {
                "algorithm": "bcrypt",
                "algorithm_source": "caddy_default",
                "realm_source": "caddy_default",
                "account_count": 1,
                "authorization_removed": True,
                "user_header": True,
            },
        )
        self.assertIn("72", item["verify"])
        self.assertIn("restricted", render_text(report))
        ids = {i for row in report["items"] for i in row["feature_ids"]}
        self.assertTrue({"A02", "H01", "H02"} <= ids)
        self.assertEqual(
            [row["account_index"] for row in report["items"] if "account_index" in row],
            [1],
        )
        self.assertTrue(report == self.inspect(body)[0])

    def test_multiple_case_sensitive_users_and_hashes(self):
        for algo, h, other in (
            ("bcrypt", self.b, bcrypt()),
            ("argon2id", self.a, argon()),
        ):
            self.private.append(other)
            rows = [self.user + " " + h, self.user.upper() + " " + other]
            body = self.auth(algo + ' "' + self.realm + '"', rows) + self.proxy(
                REMOVE_ID
            )
            report, routes = self.inspect(body)
            cfg = routes[0]["basic_auth"]
            self.assertTrue(
                cfg["realm"] == self.realm
                and cfg["users"]
                == [
                    {"user": self.user, "hash": h},
                    {"user": self.user.upper(), "hash": other},
                ]
            )
            self.assertNotIn("user_header", cfg)
            (row,) = [r["auth"] for r in report["items"] if "auth" in r]
            self.assertEqual(row["account_count"], 2)
            self.assertFalse(row["user_header"])
            self.assertEqual(row["realm_source"], "explicit")
            self.assertEqual(row["algorithm_source"], "explicit")

    def test_legacy_shape_or_list(self):
        body = self.auth("argon2id kubio")
        _, routes = self.inspect(body + ORIGIN)
        self.assertTrue(routes[0]["basic_auth"] == {"user": self.user, "hash": self.a})
        for policy in ("argon2id", "argon2id kubio", "argon2id new"):
            _, routes = self.inspect(self.auth(policy) + self.proxy())
            self.assertTrue(
                routes[0]["basic_auth"]["users"]
                == [{"user": self.user, "hash": self.a}]
            )

    def test_bcrypt_encoding_and_cost_bounds(self):
        for version in ("2a", "2b", "2y"):
            for cost in ("04", "14"):
                h = "$" + version + "$" + cost + self.b[6:]
                _, routes = self.inspect(self.auth(rows=[self.user + " " + h]) + ORIGIN)
                self.assertTrue(routes[0]["basic_auth"]["users"][0]["hash"] == h)
        for h in (
            self.b[:-1],
            self.b + "a",
            self.b[:-1] + "B",
            self.b[:28] + "B" + self.b[29:],
            self.b.replace("$2a$", "$2x$"),
            self.a,
            *[
                self.b.replace("$10$", "$" + s + "$")
                for s in ("03", "15", "31", "9", "-1")
            ],
        ):
            self.inspect(
                self.auth(rows=[self.user + " " + h]) + ORIGIN, expected="auth_hash"
            )

    def test_account_diagnostic_location_and_no_partial_output(self):
        for name, h, code in (
            (self.user, self.b, "auth_duplicate"),
            (self.user + ":x", self.b, "auth_name"),
            ("é", self.b, "auth_name"),
            ("u" * 129, self.b, "auth_name"),
            ("other", self.a, "auth_hash"),
            ("other", self.b + " extra", "auth_account"),
        ):
            rows = [self.user + " " + self.b, name + " " + h]
            body = self.auth("bcrypt", rows) + self.proxy()
            report, _ = self.inspect(body, expected=code)
            (row,) = [r for r in report["items"] if r.get("account_index") == 2]
            self.assertEqual(row["code"], code)
            self.assertEqual(row["location"]["line"], 13)
            self.assertEqual(
                row["location"]["column"], len(name) + 2 if code == "auth_hash" else 1
            )
            self.assertTrue(row["remedy"] and row["verify"])
        for alg in ("argon2id", "argon2id kubio"):
            self.inspect(
                self.auth(alg, [self.user + " " + self.b]) + ORIGIN,
                expected="auth_hash",
            )

    def test_limits_before_expansion(self):
        rows = ["u" + str(i) + " " + self.b for i in range(257)]
        for entries in ([], rows):
            self.inspect(self.auth(rows=entries) + ORIGIN, expected="auth_count")
        policy = self.auth(rows=rows[:-1])
        for n in (15, 16):
            branches = "".join(
                f"reverse_proxy /x{i} 127.0.0.1:9191\n" for i in range(n)
            )
            _, routes = self.inspect(
                policy + branches + ORIGIN,
                expected="auth_expansion" if n == 16 else None,
            )
            if n == 15:
                self.assertEqual(len(routes), n + 1)

    def test_realm_bounds(self):
        for realm in (
            "",
            "a" * 129,
            " team",
            "team ",
            "非ASCII",
            "s:pecial",
            "bad\\name",
        ):
            self.inspect(
                self.auth('bcrypt "' + realm + '"') + ORIGIN, expected="auth_realm"
            )
        self.inspect(self.auth("bcrypt " + "a" * 128) + ORIGIN)
        self.inspect(self.auth("other") + ORIGIN, expected="auth_algorithm")

    def test_reject_interpolation_context_and_spoofing(self):
        for header in (
            SEND_ID.replace(ID, "X-Other"),
            SEND_ID.replace("header_up", "header_down"),
        ):
            self.inspect(self.auth() + self.proxy(header), expected="header")
        for header in (
            SEND_ID + " suffix",
            SEND_ID.replace("{", "prefix-{"),
            SEND_ID.replace("user.id", "user.name"),
            SEND_ID + "\n" + SEND_ID,
            REMOVE_ID + "\n" + SEND_ID,
            SEND_ID + "\n" + REMOVE_ID,
        ):
            self.inspect(self.auth() + self.proxy(header), expected="auth_identity")
        self.inspect(self.proxy(), expected="auth_identity")
        self.inspect(
            self.auth() + self.proxy("header_up Authorization abc"), expected="header"
        )
        self.inspect(
            self.auth() + "request_header " + ID + " forged\n" + self.proxy(),
            expected="header",
        )
        self.inspect(
            self.auth() + self.proxy("header_down " + ID + " echo"), expected="header"
        )

    def test_reserved_identity_names_and_aliases(self):
        for field in (
            ID,
            "X_Authenticated_User",
            "x-authenticated_user",
            "X_AUTHENTICATED-USER",
        ):
            self.inspect(
                self.auth() + self.proxy("header_up " + field + " forged"),
                expected="auth_identity" if field == ID else "header",
            )
            self.inspect(
                "request_header " + field + " forged\n" + ORIGIN, expected="header"
            )
            self.inspect(
                "header {\n+" + field + " leaked\n}\n" + ORIGIN, expected="header"
            )
            self.inspect(
                "reverse_proxy @pick 127.0.0.1:9191\n" + ORIGIN,
                matcher="@pick {\n header " + field + " forged\n}\n",
                expected="match",
            )
            if field != ID:
                self.inspect(
                    self.auth() + self.proxy(SEND_ID.replace(ID, field)),
                    expected="header",
                )
                self.inspect(
                    self.auth() + self.proxy("header_down " + field + " bad"),
                    expected="header",
                )

    def test_scope_order_and_probe_policy_are_independent(self):
        prefix = self.auth()
        creds = prefix.replace(STRIP, "")
        self.inspect(creds + self.proxy(), expected="authorization_scope")
        self.inspect(prefix + "respond ok", expected="authorization_scope")
        self.inspect(prefix + prefix + self.proxy(), expected="multiple_auth")
        self.inspect(STRIP + "\n" + creds + self.proxy(), expected="header")
        proxy = self.proxy(SEND_ID + "\nhealth_uri /ready\nhealth_fails 2")
        self.inspect(prefix + proxy, expected="probe_fails_semantics")
        self.inspect(prefix + proxy, probe_counting="caddy-2.11.9")
        self.inspect(
            creds + proxy, expected="authorization_scope", probe_counting="caddy-2.11.9"
        )

    def test_explicit_exclusive_boundary(self):
        for match in ("/private", "/private/*"):
            protected = self.auth("argon2id kubio") + self.proxy(REMOVE_ID)
            for first, last in ((protected, PUBLIC), (PUBLIC, protected)):
                body = f"handle {match} {{\n{first}\n}}\nhandle {{\n{last}\n}}"
                _, routes = self.inspect(body)
                self.assertEqual(len(routes), 2)
                self.assertEqual("basic_auth" in routes[0], first == protected)
                self.assertIn("users", routes[int(first != protected)]["basic_auth"])
                self.assertTrue(routes[0]["path_ascii_case_insensitive"])
                for removal in (REMOVE_ID, "header_up -Authorization"):
                    self.inspect(
                        body.replace(PUBLIC, PUBLIC.replace(removal, "")),
                        expected="mixed_authentication",
                    )
                self.inspect(
                    body.replace(PUBLIC, "respond public"),
                    expected="mixed_authentication",
                )
                self.inspect(
                    body.replace(PUBLIC, "rewrite * /else\n" + PUBLIC),
                    expected="mixed_authentication",
                )

    def test_public_alias_must_remove_identity_and_credentials(self):
        body = self.auth() + self.proxy()
        self.inspect(body, second=site(PUBLIC, "public.test"))
        self.inspect(
            body, second=site(ORIGIN, "public.test"), expected="untrusted_public_origin"
        )
