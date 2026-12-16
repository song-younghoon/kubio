"""Sealed M29 differential. Use M28's TLS clients, never its route expectations."""

import argparse
import contextlib
import hashlib
import http.server
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import m27_reference as ref
import m28_https as base
from m27_reference import CADDY, IP, hits, require, sha
from m28_https import ALIASES, H2, IDS, USER, aliases, clock, payload

import tls

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))
import m28_guards as old

CAP = 65
RAW = old.variants("unused")["rewrite"]
QUERY = "?key=a+b&key=%2B%26&empty=&q=%20&key=end"
MARKER = "@volatile@"
VERIFY = "/verify"
FALLBACK = 'handle {\n respond "not found" 404\n}'
ORDERS = "/api/orders?view=full"
PAIR = "/api/admin/report"
H1 = ["h1-public", "h1-orders", "h1-admin", "h1-deny"]
SCENARIOS = [
    "orders",
    "previous",
    "matrix",
    "shared",
    "literal-wide",
    "literal-narrow",
    "sorted-wide",
    "sorted-narrow",
    "before",
    "after",
    "strip-before",
    "strip-after",
    "named",
    "mixed",
]


def contracts():
    """Write down the oracle independently of adaptation and migration."""
    out = {}

    def add(
        key,
        path,
        branch,
        dest=1,
        *,
        final=None,
        check=None,
        policy="session",
        gateway=VERIFY,
        slot=1,
        method="GET",
        status=200,
        channel="fresh",
        header=None,
        kind="normal",
        basic=False,
        only_x=False,
    ):
        decision = (check or path) if policy == "session" else None
        target = None
        if decision:
            target = gateway + decision[len(decision.partition("?")[0]) :]
        require(key not in out, "unique case")
        out[key] = {
            "profile": profile,
            "number": len(out) + 1,
            "path": path,
            "method": method,
            "branch": branch,
            "policy": policy,
            "forwarded": decision,
            "target": target,
            "app": dest,
            "final": (final or path) if dest else None,
            "status": status,
            "slot": slot,
            "channel": channel,
            "kind": kind,
            "plan_header": header,
            "basic": basic,
            "only_x": only_x,
        }

    profile = "orders"
    add("vertical", ORDERS, "orders", final="/internal/orders?view=full", method="POST")
    for status in (401, 403, 302, 503):
        add(
            "deny-" + str(status),
            ORDERS,
            "orders",
            None,
            method="POST",
            status=status,
            slot=status,
        )
    for tag, path in [("slash", "/api/orders/"), ("suffix", "/api/orders2")]:
        add(tag, path, "fallback", None, policy="public", status=404)
    add("case", "/API/Orders", "orders", final="/internal/orders")
    add("encoded", "/api/%6Frders", "orders", final="/internal/orders")
    add("raw-query", "/api/orders" + QUERY, "orders", final="/internal/orders" + QUERY)
    add(
        "query-marker",
        "/api/orders?trace=" + MARKER,
        "orders",
        final="/internal/orders?trace=" + MARKER,
    )
    add(
        "no-unsafe-fallback",
        "/api/%2Forders",
        "invalid",
        None,
        policy="none",
        status=404,
        only_x=True,
    )
    add(
        "no-unicode-fallback",
        "/api/%C3%A4",
        "invalid",
        None,
        policy="none",
        status=404,
        only_x=True,
    )

    profile = "previous"
    add("m28-rewrite", "/private?x=1", "previous", method="POST", final="/public?x=1")
    add("m28-denied", "/private", "previous", None, status=403, slot=403)

    profile = "matrix"
    add(H1[0], "/api/health", "health", None, policy="public", channel="h1")
    add(H1[1], "/api/orders", "customer", gateway="/customer", channel="h1")
    add(H1[2], PAIR, "admin", 2, gateway="/admin", channel="h1", method="POST", slot=2)
    add(
        H1[3],
        "/api/admin/stop",
        "admin",
        None,
        gateway="/admin",
        channel="h1",
        slot=403,
        status=403,
    )
    add("api-root", "/api", "root", final="/index")
    add("api-slash", "/api/", "customer", gateway="/customer")
    add("api-case", "/API/item", "customer", gateway="/customer")
    add("api-other", "/apix", "fallback", None, policy="public", status=404)
    add("api-admin", "/api/admin", "customer", gateway="/customer")
    add("api-admin-slash", "/api/admin/", "admin", 2, gateway="/admin")
    add("health-query", "/API/HEALTH?view=1", "health", None, policy="public")
    add("health-child", "/api/health/item", "customer", gateway="/customer")
    add("other-host", PAIR, "other", None, policy="none", kind="other", status=404)
    add("public-shared", "/api/status", "public", policy="public", method="POST")
    add(
        "alias-shared",
        "/api/status",
        "public",
        policy="public",
        kind="aliases",
        only_x=True,
    )
    add("alias-admin", PAIR, "admin", 2, gateway="/admin", kind="aliases", only_x=True)
    add(H2[0], "/api/a?stream=1", "customer", gateway="/customer", channel="h2")
    add(
        H2[1],
        "/api/admin/b?stream=3",
        "admin",
        None,
        gateway="/admin",
        channel="h2",
        slot=401,
        status=401,
    )
    add(
        H2[2],
        "/api/admin/c?stream=5",
        "admin",
        2,
        gateway="/admin",
        slot=2,
        channel="h2",
    )

    profile = "shared"
    add("replace", "/switch" + QUERY, "replace", final="/dest?v=1&v=2", method="POST")
    add("insert", "/switch", "replace", final="/dest?v=1&v=2")
    add("delete", "/clear?blank=&key=x", "delete", final="/dest")
    add("clear-empty", "/clear", "delete", final="/dest", method="HEAD")
    add("keep", "/keep?blank=", "keep", final="/dest?blank=")
    add("replace-denied", "/switch?v=secretless", "replace", None, status=403, slot=403)
    add("keep-path", "/other?b=%2f", "keep-path")

    for profile in ["literal-wide", "literal-narrow", "sorted-wide", "sorted-narrow"]:
        wide = profile == "literal-wide"
        add(
            profile, PAIR, "wide" if wide else "narrow", 1 if wide else 2, method="POST"
        )
        add(profile + "-base", "/api/admin", "wide")

    for profile in ("before", "after"):
        before = profile == "before"
        add(
            profile + "-original",
            "/entry?view=one",
            "original",
            None if before else 1,
            check="/internal/entry?view=one" if before else None,
            final="/internal/entry?view=one",
            method="POST",
            status=403 if before else 200,
        )
        add(
            profile + "-changed",
            "/ticket?view=two",
            "changed",
            2 if before else None,
            check="/internal/ticket?view=two" if before else None,
            final="/internal/ticket?view=two",
            method="POST",
            status=200 if before else 403,
        )
        add(
            profile + "-replace",
            "/switch?a=1",
            "replace",
            check="/fixed?key=two" if before else None,
            final="/fixed?key=two",
        )
        add(
            profile + "-delete",
            "/clear?a=1",
            "delete",
            check="/fixed" if before else None,
            final="/fixed",
        )

    for profile in ("strip-before", "strip-after"):
        before = profile == "strip-before"
        for label, prefix, suffix in [
            ("root", "/api", "/"),
            ("item", "/API", "/foo?q="),
            ("encoded", "/api", "/a%20b" + QUERY),
            ("once", "/api", "/api/twice"),
        ]:
            add(
                profile + "-" + label,
                prefix + suffix,
                "strip",
                final=suffix,
                check=suffix if before else None,
            )
        add(profile + "-base", "/api", "fallback", None, policy="public", status=404)

    profile = "named"
    for label, path, method, header in [
        ("all", PAIR + "?plan=blue", "POST", "blue"),
        ("semicolon", PAIR + "?plan=blue;z=red", "POST", "blue"),
        ("semicolon-context", PAIR + "?a=1;z=2&plan=blue", "POST", "blue"),
        ("repeated", PAIR + "?plan=red&plan=blue", "POST", "blue"),
        ("method", PAIR + "?plan=blue", "GET", "blue"),
        ("head", PAIR + "?plan=blue", "HEAD", "blue"),
        ("field", PAIR + "?plan=blue", "POST", "red"),
        ("missing-field", PAIR + "?plan=blue", "POST", None),
        ("value", PAIR + "?plan=red", "POST", "blue"),
        ("missing-value", PAIR, "POST", "blue"),
        ("path", "/api/user?plan=blue", "POST", "blue"),
    ]:
        special = label in ("all", "repeated")
        add(
            "and-" + label,
            path,
            "special" if special else "customer",
            2 if special else 1,
            gateway="/admin" if special else "/customer",
            header=header,
            method=method,
        )

    profile = "mixed"
    add(
        "basic-id",
        "/staff/report",
        "staff",
        2,
        policy="basic",
        basic=True,
        channel="h1",
        slot=3,
    )
    add("session-id", "/private", "private", channel="h1", method="POST")
    add(
        "basic-wrong",
        "/staff/report",
        "staff",
        None,
        policy="basic",
        status=401,
        channel="h1",
    )
    add(
        "session-wrong",
        "/private",
        "private",
        None,
        status=401,
        channel="h1",
        basic=True,
        slot=3,
    )
    add("basic-boundary", "/staff", "fallback", None, policy="public", status=404)
    return out


def route(target, *, gate=VERIFY, rewrite="", before=False):
    change = ""
    if rewrite:
        change = (
            "uri strip_prefix /api" if rewrite == "strip" else "rewrite * " + rewrite
        ) + "\n"
    return f"""route {{
{change if before else ""}forward_auth {IP}:9191 {{
 uri {gate}
 copy_headers {old.COPY.removeprefix("copy_headers ")}
}}
request_header -Authorization
request_header -Cookie
{"" if before else change}reverse_proxy {IP}:{target}
}}"""


def handle(match, *args, **kwargs):
    return f"handle {match} {{\n{route(*args, **kwargs)}\n}}"


def source(t):
    profile = t.profile
    p1, p2 = t.ports["app1"], t.ports["app2"]
    wide = handle("/api/*", p1)
    narrow = handle("/api/admin/*", p2)
    named = ""
    if profile == "previous":
        return RAW
    if profile == "orders":
        rows = [handle("/api/orders", p1, rewrite="/internal/orders")]
    elif profile == "matrix":
        remove = "\n".join("header_up -" + h for h in ("Authorization", "Cookie", *IDS))
        rows = [
            handle("/api", p1, rewrite="/index"),
            'handle /api/health {\n respond "healthy" 200\n}',
            f"handle /api/status {{\nreverse_proxy {IP}:{p1} {{\n{remove}\n}}\n}}",
            handle("/api/admin/*", p2, gate="/admin"),
            handle("/api/*", p1, gate="/customer"),
        ]
    elif profile == "shared":
        rows = [
            handle("/switch", p1, rewrite="/dest?v=1&v=2"),
            handle("/clear", p1, rewrite="/dest?"),
            handle("/keep", p1, rewrite="/dest"),
            handle("/other", p1),
        ]
    elif profile.startswith(("sorted-", "literal-")):
        rows = [wide, narrow] if profile.endswith("-wide") else [narrow, wide]
    elif profile in ("before", "after"):
        rows = [
            handle(path, dest, rewrite=uri, before=profile == "before")
            for path, dest, uri in [
                ("/entry", p1, "/internal/entry"),
                ("/ticket", p2, "/internal/ticket"),
                ("/switch", p1, "/fixed?key=two"),
                ("/clear", p1, "/fixed?"),
            ]
        ]
    elif profile == "strip-before":
        rows = [wide.replace("handle ", "handle_path ", 1)]
    elif profile == "strip-after":
        rows = [handle("/api/*", p1, rewrite="strip")]
    elif profile == "named":
        named = """@high {
 path /api/admin/*
 method POST
 header X-Plan blue
 query plan=blue
}
"""
        rows = [
            handle("@high", p2, gate="/admin"),
            handle("/api/*", p1, gate="/customer"),
        ]
    else:
        require(profile == "mixed", "known profile")
        rows = [
            f"""handle /staff/* {{
 route {{
  basic_auth bcrypt team {{
   {t.name} {t.digest}
  }}
  request_header -Authorization
  request_header -Cookie
  reverse_proxy {IP}:{p2} {{
   header_up X-Authenticated-User {{http.auth.user.id}}
  }}
 }}
}}""",
            handle("/private", p1),
        ]
    body = "\n".join(rows + [FALLBACK])
    if not profile.startswith("sorted-"):
        body = "route {\n" + body + "\n}"
    return old.source().partition("    route {")[0] + named + body + "\n}\n"


def plan(files, hashes=None):
    return {
        "schema": "m29-routing-1",
        "cap_s": CAP,
        "estimate_s": {"setup": 3, "conversions": 12, "exchanges": 8, "cleanup": 3},
        "executables": {k: str(v) for k, v in files.items()},
        "sha256": hashes or {k: sha(v) for k, v in files.items()},
        "sources": {
            p.name: sha(p)
            for p in [
                Path(__file__),
                Path(__file__).with_name("m29_receipts.py"),
                old.TEMPLATE,
                *(Path(m.__file__) for m in [old, ref, base, tls]),
            ]
        },
        "previous": hashlib.sha256(RAW.encode()).hexdigest(),
        "cases": contracts(),
        "contracts": [
            "Pinned 2.11.9 and generated TOML, identical client inputs, separate HTTPS process lifetimes. Keep only synthetic URIs, never session values. @volatile@ denotes an ephemeral marker.",
            "The session service checks both credentials. For slot 1, allow /entry but deny /internal/entry and deny /ticket but allow /internal/ticket. The answer depends on the received URI.",
            "Public and Basic never call the session server. Session calls issue exactly one empty GET to target, forwarded URI and method unchanged at that phase. Approval 204, denial status/body/location/challenge preserved. No approval response material leaks.",
            "Application number, final raw URI, identity ordinals, method, and POST bytes must match. One receipt or none. No Cookie, Authorization, unverified ID or duplicate POST.",
            "Compare status and response body except unmatched Host (Caddy empty 200, Kubio 404, neither contacts origin). Ignore only Date, Server and framing. Unsafe path rejection and alias injection are X-only.",
            "Reject adoption on any wrong origin, lost session, bypass, secret hit, ordering, count, isolation or hash failure. Check H1 alternation and overlapping H2 completion in order 5,3,1.",
        ],
    }


def convert(t, files, record):
    root = t.root
    src = root / "v1.Caddyfile"
    ref.stage(src, source(t))
    cfg = record["configs"] = [{}]
    meta = cfg[0]
    meta["input"] = sha(src)
    opts = ["--auth-input", "session", "--http-listen", f"{IP}:{t.ports['http']}"]

    def cmd(stage, *args):
        record["stage"] = stage
        proc = subprocess.run(
            args,
            cwd=root,
            env=ref.env(root),
            timeout=5,
            capture_output=True,
            check=False,
        )
        # The adapter returns a private config containing a BASIC hash. Inspect
        # only an in-memory projection; never expose config bytes or stderr.
        scan = proc.stderr + (b"" if stage == "adapt" else proc.stdout)
        require(not hits(scan, t.private), "sensitive diagnostics")
        if proc.returncode and stage == "inspect":
            meta["blocked"] = [
                item["code"]
                for item in json.loads(proc.stdout)["items"]
                if item["decision"] == "unsupported"
            ]
        require(proc.returncode == 0, "command failed")
        return proc.stdout

    adapted = json.loads(
        cmd("adapt", files["C"], "adapt", "--adapter", "caddyfile", "--config", src)
    )

    def adapters(node):
        if isinstance(node, list):
            for v in node:
                yield from adapters(v)
        if isinstance(node, dict):
            if "match" in node:
                for matcher in node["match"]:
                    if isinstance(matcher, dict):
                        yield from matcher.get("path", [])
            for value in node.values():
                yield from adapters(value)

    meta["adapter_paths"] = list(adapters(adapted["apps"]["http"]))
    cmd("validate", files["C"], "validate", "--adapter", "caddyfile", "--config", src)
    info = json.loads(
        cmd("inspect", files["cli"], "inspect", src, *opts, "--format", "json")
    )
    old.VALIDATOR.validate(info)
    require(info["status"] == "ready", "inspect readiness")
    for stamp, label in [("-repeat", "regenerated"), ("", "generated")]:
        path = root / ("v1" + stamp + ".toml")
        report = path.with_suffix(".json")
        cmd(
            label,
            files["cli"],
            "convert",
            src,
            *opts,
            "--kubio",
            files["X"],
            "--out",
            path,
            "--report",
            report,
        )
        require(
            all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in [path, report]),
            "file permissions",
        )
        require(not hits(report.read_bytes(), t.private), "report privacy")
        data = json.loads(report.read_bytes())
        old.VALIDATOR.validate(data)
        require(data["validation"] == "passed", "publish")
        meta[label] = sha(path)
    cmd("check", files["X"], "check", "-c", path)
    require(
        sha(src) == meta["input"]
        and sha(path) == meta["generated"] == meta["regenerated"],
        "immutability",
    )
    meta.update(
        checked=sha(path),
        report=sha(report),
        mode="0600",
        secret_hits=0,
        validated=True,
    )


@contextlib.contextmanager
def web(handler, port=0):
    class Server(http.server.ThreadingHTTPServer):
        def handle_error(self, *_):
            self.failed = True

    with Server((IP, port), handler) as server:
        server.failed = False
        thread = threading.Thread(
            target=server.serve_forever, args=(0.01,), daemon=True
        )
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(1)
            require(not server.failed, "origin errors")


class Trial(base.Trial):
    def __init__(self, root, profile):
        super().__init__(root, profile)
        self.cases = {k: c for k, c in contracts().items() if c["profile"] == profile}
        self.keys = {str(c["number"]): k for k, c in self.cases.items()}
        self.query = self.token()
        self.name = self.token()
        pw = self.token().encode()
        self.basic = ref.token(self.name, pw)
        self.private.append(self.basic)
        if profile == "mixed":
            self.digest = ref.hasher(root, "bcrypt", pw)
            self.private.append(self.digest)
        for slot in [401, 403, 302, 503]:
            self.cookie[slot] = "sid=" + self.token()
            self.bearer[slot] = "Bearer " + self.token()
        self.serial = None

    def target(self, case):
        return case["path"].replace(MARKER, self.query)

    def redact(self, uri):
        # Permit planned public fixture addresses only. Unknown bytes cannot
        # appear on disk, even if the record fails verification.
        if isinstance(uri, str):
            safe = uri.replace(self.query, MARKER)
            if any(
                safe == c[k]
                for c in self.cases.values()
                for k in ("path", "forwarded", "target", "final")
            ):
                return safe
        return "unexpected"

    def headers(self, c):
        if c["basic"]:
            fields = [("Cookie", self.cookie[2]), ("Authorization", self.basic)]
        else:
            fields = [
                ("Cookie", self.cookie[c["slot"]]),
                ("Authorization", self.bearer[c["slot"]]),
            ]
        fields.append(("X-Case", str(c["number"])))
        if c["kind"] == "aliases":
            fields.extend((name, "untrusted") for name in ALIASES)
        if c["plan_header"]:
            fields.append(("X-Plan", c["plan_header"]))
        return fields

    def handler(self, app):
        fixture = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_GET(self):
                self.connection.settimeout(5)
                h = self.headers
                if app:
                    key = fixture.keys[h["X-Case"]]
                elif fixture.serial:
                    key = fixture.serial
                else:
                    # Parallel requests have disjoint URI proofs. Do not rely on
                    # an extra client header being sent to the decision server.
                    key = next(
                        k
                        for k in H2
                        if fixture.target(fixture.cases[k]) == h["X-Forwarded-Uri"]
                    )
                c = fixture.cases[key]
                row = {
                    "number": c["number"],
                    "case": key,
                    "start": clock(),
                    "port": self.server.server_port,
                    "method": self.command,
                    "uri": fixture.redact(self.path),
                    "aliases": aliases(h),
                    "host_ok": h.get_all("Host") == [fixture.authority(c)],
                    "chunked": "Transfer-Encoding" in h,
                }
                fixture.run["app" if app else "auth"].append(row)
                data = self.rfile.read(int(h.get("Content-Length", 0)))
                row.update(size=len(data))
                if app:
                    fixture.business(self, app, c, row, data)
                else:
                    fixture.gateway(self, key, row)

            do_HEAD = do_POST = do_GET

        return Handler

    def gateway(self, http, key, row):
        h = http.headers
        forwarded = h["X-Forwarded-Uri"]
        slot = next(
            (
                i
                for i in self.cookie
                if h.get_all("Cookie") == [self.cookie[i]]
                and h.get_all("Authorization") == [self.bearer[i]]
            ),
            0,
        )
        status = slot if slot in (401, 403, 302, 503) else 204 if slot else 401
        if status == 204 and forwarded.partition("?")[0] in (
            "/internal/entry",
            "/ticket",
        ):
            status = 403
        row.update(
            slot=slot,
            forwarded=self.redact(forwarded),
            verb=h["X-Forwarded-Method"],
            single=len(h.get_all("X-Forwarded-Uri", []))
            == len(h.get_all("X-Forwarded-Method", []))
            == 1,
            identity=sum(len(h.get_all(name, [])) for name in IDS),
            status=status,
        )
        if key in H2:
            self.ready.wait(4)
            if key != H2[-1]:
                require(self.gates[key].wait(4), "H2 completion")
        row["answer"] = clock()
        http.send_response(status)
        if status == 204:
            http.send_header("Remote-User", self.ids[slot][0])
            http.send_header("Remote-Groups", self.ids[slot][1])
        elif status == 401:
            http.send_header("WWW-Authenticate", 'Bearer realm="session"')
        elif status == 302:
            http.send_header("Location", "/login")
        self.respond(http, b"" if status == 204 else b"denied")

    def business(self, http, app, c, row, data):
        h = http.headers
        ids = {}
        for i, field in enumerate(IDS):
            for val in h.get_all(field, []):
                slot = next(
                    (s for s, values in self.ids.items() if values[i % 2] == val), -1
                )
                if field == USER and val == self.name:
                    slot = 3
                ids.setdefault(field, []).append(slot)
        row.update(
            app=app,
            body_ok=data == payload(c),
            identities=ids,
            credentials=sum(
                len(h.get_all(name, [])) for name in ("Authorization", "Cookie")
            ),
            answer=clock(),
        )
        http.send_response(200)
        self.respond(http, b"OK")

    def finish(self, key, status, headers, body):
        challenge = []
        if status == 401:
            challenge = [
                'Basic realm="team"'
                if self.cases[key]["policy"] == "basic"
                else 'Bearer realm="session"'
            ]

        def fields(name):
            return [val for k, val in headers if k.lower() == name.lower()]

        self.run["clients"][key].update(
            end=clock(),
            status=status,
            challenge_ok=fields("WWW-Authenticate") == challenge,
            location_ok=fields("Location") == (["/login"] if status == 302 else []),
            secret_hits=hits(repr(headers).encode() + body, self.private),
            exposure=sum(
                len(fields(k))
                for k in [*IDS, *ALIASES, "Authorization", "Cookie", "Set-Cookie"]
            ),
            body={
                b"": "empty",
                b"OK": "ok",
                b"denied": "denied",
                b"not found": "fallback",
                b"healthy": "healthy",
            }.get(body, "other"),
        )

    def exercise(self, activate):
        with contextlib.ExitStack() as stack:
            keep = None
            for key, c in self.cases.items():
                if c["only_x"] and self.arm == "C":
                    continue
                if key in H2:
                    if key == H2[0]:
                        self.serial = None
                        self.h2()
                    continue
                self.serial = key
                if c["channel"] == "h1":
                    if keep is None:
                        keep = stack.enter_context(self.connect())
                    self.h1(key, keep)
                else:
                    with self.connect() as sock:
                        self.h1(key, sock)

    def execute(self, files, record):
        tls.openssl(self.root)
        self.private.append((self.root / "leaf.key").read_bytes().splitlines()[1])
        record["cert_sha256"] = sha(self.root / "leaf.pem")
        # These ports belong to the literal user example and historical input.
        # A bind conflict is a failed fixture, never permission to stop a service.
        with (
            web(self.handler(0), 9191) as auth,
            web(self.handler(1), 9101) as one,
            web(self.handler(2)) as two,
        ):
            self.ports.update(
                auth=auth, app1=one, app2=two, tls=18443, http=tls.ports(1)[0]
            )
            record["ports"] = self.ports.copy()
            # M28 client helper builds unused reload arguments. Admin is off.
            self.ports["admin"] = 0
            convert(self, files, record)
            for arm in "CX":
                record["stage"] = arm
                self.trial(files[arm], arm, record.setdefault(arm, {}))
            record["stage"] = "complete"


def branch(profile, result, auth, app):
    """Classify the observed branch only from response and receiver evidence."""
    if auth:
        endpoint = auth["uri"].partition("?")[0]
        if endpoint != "/verify":
            if endpoint == "/admin" and profile == "named":
                return "special"
            return endpoint.removeprefix("/")
        if profile.startswith(("literal-", "sorted-")):
            return "wide" if app and app["app"] == 1 else "narrow"
        if profile.startswith("strip-"):
            return "strip"
        if profile in ("before", "after", "shared"):
            path = auth["forwarded"].partition("?")[0]
            if profile == "before" and path == "/fixed":
                return "replace" if "?" in auth["forwarded"] else "delete"
            return {
                "/entry": "original",
                "/internal/entry": "original",
                "/ticket": "changed",
                "/internal/ticket": "changed",
                "/switch": "replace",
                "/clear": "delete",
                "/keep": "keep",
                "/other": "keep-path",
            }.get(path, "unknown")
        return {"mixed": "private", "matrix": "root"}.get(profile, profile)
    if app:
        return "staff" if app["app"] == 2 else "public"
    if result["body"] == "fallback":
        return "fallback"
    if result["body"] == "healthy":
        return "health"
    if result["status"] == 401:
        return "staff"
    return "other" if profile == "matrix" else "invalid"


def execute(files, path, seal):
    start = time.monotonic()
    ledger = {"seal": sha(seal), "runs": {}, "complete": False}
    private = []
    saved = os.umask(0o077)

    def expired(*_):
        raise TimeoutError("deadline")

    prev = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, CAP - 6)
    try:
        common = None
        for profile in SCENARIOS:
            with tempfile.TemporaryDirectory(
                dir=os.environ["KUBIO_WORK"], prefix="r."
            ) as tmp:
                t = Trial(Path(tmp), profile)
                # One ephemeral credential pair across profiles, in particular
                # the before/after decision-order counterfactuals.
                if common is None:
                    common = (t.cookie[1], t.bearer[1])
                t.cookie[1], t.bearer[1] = common
                t.private.extend(
                    v.split("=", 1)[-1].removeprefix("Bearer ") for v in common
                )
                data = ledger["runs"][profile] = {}
                try:
                    t.execute(files, data)
                    for arm in "CX":
                        run = data[arm]
                        auth = {r["case"]: r for r in run["auth"]}
                        app = {r["case"]: r for r in run["app"]}
                        for key, client in run["clients"].items():
                            client["branch"] = branch(
                                profile, client, auth.get(key), app.get(key)
                            )
                finally:
                    private.extend(t.private)
        ledger["complete"] = True
    except BaseException as err:  # noqa: BLE001 - keep diagnostics secret-free
        pos = err.__traceback__
        stack = []
        while pos:
            stack.append([Path(pos.tb_frame.f_code.co_filename).name, pos.tb_lineno])
            pos = pos.tb_next
        ledger["stopped"] = {"type": type(err).__name__, "stack": stack}
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prev)
        os.umask(saved)
        ledger["elapsed_s"] = round(time.monotonic() - start, 5)
        ledger["secret_hits"] = hits(
            json.dumps(ledger).encode() + seal.read_bytes(), private
        )
        if ledger["secret_hits"]:
            ledger = {"complete": False, "secret_hits": ledger["secret_hits"]}
        ref.stage(path, json.dumps(ledger, indent=2) + "\n")


def audit(path):
    from m29_receipts import mutation_checks, replay

    seal = path.with_suffix(".plan.json")
    expected = json.loads(seal.read_bytes())
    ledger = json.loads(path.read_bytes())
    files = {k: Path(v) for k, v in expected["executables"].items()}
    require(
        set(files) == {"C", "X", "cli"}
        and expected == plan(files, expected["sha256"])
        and expected["sha256"]["C"] == ref.PIN
        and sha(seal) == ledger["seal"],
        "dry run seal",
    )
    require(
        ledger["complete"]
        and not ledger["secret_hits"]
        and 0 < ledger["elapsed_s"] < CAP,
        "unsafe or incomplete",
    )
    return replay(expected, ledger) | {"mutations": mutation_checks(expected, ledger)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--audit", type=Path)
    mode.add_argument("--output", type=Path)
    parser.add_argument("--cli", type=Path)
    parser.add_argument("--kubio", type=Path)
    parser.add_argument("--caddy", type=Path, default=CADDY)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.output:
        files = {
            "C": args.caddy.resolve(),
            "X": args.kubio.resolve(),
            "cli": args.cli.resolve(),
        }
        require(
            files["C"] == CADDY and sha(CADDY) == ref.PIN and not args.output.exists(),
            "pinned fresh output",
        )
        expected = plan(files)
        seal = args.output.with_suffix(".plan.json")
        if args.dry_run:
            return ref.stage(seal, json.dumps(expected, indent=2) + "\n")
        require(json.loads(seal.read_bytes()) == expected, "run --dry-run first")
        execute(files, args.output, seal)
    print(json.dumps(audit(args.audit or args.output), sort_keys=True))


if __name__ == "__main__":
    main()
