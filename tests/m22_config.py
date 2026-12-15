"""M22 configuration boundaries. Runs only kubio check, never run or reload."""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

HEADER = """[server]
http_listen = "127.0.0.1:9000"
[upstream.plain]
targets = ["http://127.0.0.1:9001", "http://127.0.0.1:9002"]
[upstream.mixed]
targets = ["http://127.0.0.1:9001", "https://127.0.0.1:9002"]
[[site]]
host = "config.test"
tls = "off"
[[site.route]]
"""
FIXED = "respond = { status = 200 }"
PROXY = 'proxy = "http://127.0.0.1:9001"'
STATIC = 'files = { root = "public", canonical_uris = true }'
PREFIX = 'path_prefix = "/api"'
STRIP = PREFIX + "\nstrip_prefix = true"
REWRITE = 'rewrite = "/target"'
REDIR = 'redirect = "/new"'
FORWARD = 'forward_auth = "http://127.0.0.1:9003/auth"'
# Test-only fixture also used by core.py.
BASIC = 'basic_auth = { user = "reader", hash = "$argon2id$v=19$m=8192,t=1,p=1$jx3MJpqPgMrMzJ3WKdBc9A$V4A6W4DyjnOmPf+5Wo9mo8qDMgXvofvBXF17NC6cX1o" }'
APPEND = 'append_response_headers = { Link = ["</a>"] }'


def cases():
    # ID, diagnostic substring or None for valid documents, route fields.
    yield "legacy", None, STRIP, PROXY
    yield "rewrite-drop", None, PROXY, REWRITE, 'rewrite_query = ""'
    yield "rewrite-encoded", None, PROXY, REWRITE, 'rewrite_query = "q=%20&n=2&n=3"'
    yield "auth-strip", None, FORWARD, STRIP, "descendants_only = true", PROXY
    yield (
        "basic-case",
        None,
        BASIC,
        'path = "/private"',
        "path_ascii_case_insensitive = true",
        FIXED,
    )
    yield "named-http", None, "preserve_host = true", 'upstream = "plain"'
    yield "local-errors", None, STATIC, 'errors = { 400 = "invalid", 599 = "last" }'
    yield (
        "repeat-max",
        None,
        FIXED,
        "append_response_headers = { Link = " + json.dumps(["</a>"] * 32) + " }",
    )
    for status in (301, 302, 303, 307, 308):
        yield (
            f"redirect-{status}",
            None,
            REDIR,
            f"redirect_status = {status}",
            "preserve_query = true",
        )
    for mode, path in [("root", 'path_prefix = "/"'), ("exact", 'path = "/only"')]:
        yield (
            "descendants-" + mode,
            "descendants_only",
            FIXED,
            path,
            "descendants_only = true",
        )
    yield (
        "missing-case-path",
        "path_ascii_case_insensitive",
        FIXED,
        "path_ascii_case_insensitive = true",
    )
    yield "ambiguous-match", "choose path", FIXED, PREFIX, 'path = "/api"'
    yield "missing-strip-prefix", "strip_prefix", PROXY, "strip_prefix = true"
    yield "strip-rewrite", "strip_prefix", STRIP, REWRITE, PROXY
    yield "unsafe-path", "absolute URL path", 'path = "/a/../b"', FIXED
    yield "canonical-strip", "canonical_uris", STATIC, STRIP
    yield "canonical-rewrite", "canonical_uris", STATIC, REWRITE
    yield "proxy-errors", "route.errors", PROXY, 'errors = { 404 = "missing" }'
    for code in (399, 600):
        yield (
            f"local-status-{code}",
            "route.errors",
            STATIC,
            f'errors = {{ {code} = "bad" }}',
        )
    yield "query-alone", "rewrite_query", PROXY, 'rewrite_query = "q=1"'
    for i, bad in enumerate(
        [
            "?a=1",
            "a=#fragment",
            "q=a b",
            "x=한",
            "q=%",
            "q=%1",
            "q=%zz",
            "x=\\path",
            "x=\r\nleak",
        ]
    ):
        yield (
            f"bad-query-{i}",
            "rewrite_query",
            PROXY,
            REWRITE,
            "rewrite_query = " + json.dumps(bad),
        )
    yield (
        "query-on-redirect",
        "rewrite_query",
        REDIR,
        "preserve_query = true",
        REWRITE,
        'rewrite_query = "q=1"',
    )
    yield "status-alone", "redirect_status", FIXED, "redirect_status = 303"
    yield "preserve-alone", "preserve_query", FIXED, "preserve_query = true"
    yield (
        "ambiguous-redirect",
        "preserve_query",
        'redirect = "/new?x=1"',
        "preserve_query = true",
    )
    yield "scheme-relative", "redirect", 'redirect = "//other.test"'
    for code in (200, 300, 304, 305, 306, 309, 400):
        yield (
            f"bad-redirect-{code}",
            "redirect_status",
            REDIR,
            f"redirect_status = {code}",
        )
    for name, fld in [
        ("fixed", FIXED),
        ("tls", 'proxy = "https://127.0.0.1:9001"'),
        ("h2c", 'proxy = "h2c://127.0.0.1:9001"'),
        ("mixed", 'upstream = "mixed"'),
    ]:
        yield f"bad-preserve-{name}", "preserve_host", fld, "preserve_host = true"
    yield (
        "forbidden-host-edit",
        "framing",
        PROXY,
        "preserve_host = true",
        'request_headers = { Host = "other.test" }',
    )
    yield (
        "forbidden-length-edit",
        "framing",
        FIXED,
        'response_headers = { Content-Length = "1" }',
    )
    yield (
        "append-set",
        "append_response_headers",
        FIXED,
        APPEND,
        'response_headers = { link = "</a>" }',
    )
    yield (
        "append-remove",
        "append_response_headers",
        FIXED,
        APPEND,
        'remove_response_headers = ["LINK"]',
    )
    for i, items in enumerate(
        [
            "Link = []",
            'Link = ["</a>"], link = ["</b>"]',
            'Set-Cookie = ["do-not-print\\r\\nx: bad"]',
            "Link = " + json.dumps(["</a>"] * 33),
            'Host = ["other.test"]',
            'Connection = ["close"]',
            'Location = ["/x"]',
        ]
    ):
        yield (
            f"bad-append-{i}",
            "append_response_headers",
            FIXED,
            "append_response_headers = { " + items + " }",
        )
    yield "auth-methods", "choose basic_auth", PROXY, STRIP, BASIC, FORWARD
    yield (
        "unsafe-auth",
        "basic_auth",
        PROXY,
        STRIP,
        'basic_auth = { user = "reader", hash = "do-not-print" }',
    )
    yield "unknown-key", "unknown field", PROXY, 'unknown_option = "do-not-print"'


def main():
    binary = Path(os.environ["KUBIO"]).resolve()
    passed = {}
    with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as directory:
        root = Path(directory)
        (root / "public").mkdir()
        conf = root / "config.toml"
        for name, diagnostic, *fields in cases():
            assert name not in passed, name
            conf.write_text(HEADER + "\n".join(fields) + "\n")
            p = subprocess.run(
                [binary, "check", "-c", conf],
                check=False,
                timeout=2,
                capture_output=True,
                text=True,
            )
            assert "do-not-print" not in p.stdout + p.stderr, name
            assert not (root / ".kubio").exists(), name
            assert p.returncode == int(diagnostic is not None), (
                name,
                p.returncode,
                p.stderr,
            )
            if diagnostic is None:
                assert p.stdout.rstrip().endswith(" OK"), name
            else:
                assert re.search(r"config\.toml:[1-9]\d*:[1-9]\d*:", p.stderr), (
                    name,
                    p.stderr,
                )
                assert diagnostic in p.stderr, (name, p.stderr)
            passed[name] = p.returncode
    print(
        json.dumps(
            {
                "valid": len(passed) - sum(passed.values()),
                "rejected": sum(passed.values()),
                "exits": passed,
            }
        )
    )


if __name__ == "__main__":
    main()
