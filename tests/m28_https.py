"""Sealed HTTPS differential for external sessions. No credentials leave the fixture."""

import argparse
import contextlib
import http.client
import http.server
import json
import os
import secrets
import signal
import stat
import tempfile
import threading
import time
import tomllib
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import h2.connection
import h2.events
import m27_reference as ref
from m27_reference import CADDY, HOST, IP, hits, require, sha

import tls

CAP = 70
USER = "X-Authenticated-User"
GROUP = "X-Authenticated-Groups"
RU, RG = "Remote-User", "Remote-Groups"
IDS = [USER, GROUP, RU, RG]
ALIASES = [
    "X_Authenticated-User",
    "x-authenticated_user",
    "x_authenticated_user",
    "X_Authenticated-Groups",
    "x-authenticated_groups",
    "x_authenticated_groups",
    "Remote_User",
    "Remote_Groups",
]
BOTH = {RU: USER, RG: GROUP}
PROFILES = {
    "none": {},
    "one": {RU: USER},
    "direct": {RU: RU, RG: RG},
    "reverse": {USER: RU, GROUP: RG},
    "canonical": {USER: USER, GROUP: GROUP},
    "exact": BOTH,
    "prefix": BOTH,
    "session": BOTH,
}
H2 = ["parallel-one", "parallel-deny", "parallel-two"]
clock = time.monotonic_ns


def expectations():
    cases = {}

    def add(
        name,
        *,
        profile="session",
        slot=1,
        status=200,
        path="/gw",
        method="GET",
        channel="fresh",
        v=1,
        kind="normal",
        sizes=None,
        public=False,
        cookie=True,
        auth=True,
        differs=None,
    ):
        cases[name] = {
            "number": len(cases) + 1,
            "profile": profile,
            "slot": slot,
            "auth_status": status,
            "path": path,
            "method": method,
            "channel": channel,
            "attempt": v,
            "kind": kind,
            "sizes": sizes,
            "public": public,
            "cookie": cookie,
            "authorization": auth,
            "allowed_difference": differs,
        }

    add("no-copy", profile="none")
    add("user-only", profile="one", slot=2)
    add("direct-block", profile="direct")
    add("direct-empty", profile="direct", kind="empty", differs="untrusted_input")
    add("reverse", profile="reverse")
    add("canonical", profile="canonical")
    add("exact-ok", profile="exact", path="/private")
    add("exact-case-deny", profile="exact", path="/PrIvAtE", status=403)
    add("exact-slash-public", profile="exact", path="/private/", public=True)
    add("prefix-public-base", profile="prefix", path="/private", public=True)
    add("prefix-sibling", profile="prefix", path="/privately", public=True)
    add("prefix-slash-deny", profile="prefix", path="/private/", status=401)
    add("prefix-case-post", profile="prefix", path="/PRIVATE/data", method="POST")
    add(
        "other-host",
        profile="prefix",
        path="/private/data",
        kind="other",
        differs="unmatched_host",
    )
    add("cookie-post", status=204, method="POST", auth=False)
    add("encoded-uri", path="/my%20api", kind="encoded")
    add("head", method="HEAD")
    add("large-post", method="POST", kind="large")
    add("bearer-only", cookie=False, status=202)
    add("client-extra", kind="extra", differs="extra_input")
    add("client-identities", kind="spoof", differs="untrusted_input")
    add("client-aliases", kind="aliases", differs="kubio_extra_probe")
    add("missing", kind="missing", differs="untrusted_input")
    add("empty", kind="empty", differs="untrusted_input")
    add("user-missing", kind="groups")
    add("groups-missing", kind="user")
    add("hop-by-hop", kind="hop", differs="hop_removal")
    add("response-headers", kind="echo", differs="response_id_filter")
    add("user-limit", sizes=[256, 64])
    add("groups-limit", sizes=[64, 1024])
    add("aggregate-limit", sizes=[256, 896])
    for name, sizes in [
        ("user-over", [257, 64]),
        ("groups-over", [64, 1025]),
        ("combined-over", [256, 897]),
    ]:
        add(name, sizes=sizes, kind="invalid", differs="reject_size")
    for what in ["user", "groups"]:
        add("duplicate-" + what, kind="duplicate-" + what, differs="reject_duplicate")
    add("unauthorized", slot=0, cookie=False, auth=False, status=401)
    add("forbidden-post", status=403, method="POST")
    add("login", status=302)
    add("server-error", status=503)
    add("alternate-one", channel="h1")
    add("alternate-two", channel="h1", slot=2)
    add("alternate-denied", channel="h1", slot=2, status=403)
    add("alternate-return", channel="h1")
    for name, slot, status in zip(H2, [1, 0, 2], [200, 401, 204], strict=True):
        add(name, channel="h2", slot=slot, status=status, cookie=bool(slot), auth=False)
    add("events", channel="sse", path="/events")
    add("revoked-on-h1", channel="h1", kind="revoked", status=401)
    add("v2-new-target", v=2, slot=2)
    add("v2-denied", v=2, status=401, kind="revoked")
    add("rejected-v3", v=3, slot=2)
    return cases


def plan(files, hashes=None):
    return {
        "schema": "m28-https-1",
        "cap_s": CAP,
        "estimate_s": {"setup": 5, "conversions": 10, "exchanges": 12, "cleanup": 5},
        "executables": {k: str(v) for k, v in files.items()},
        "sha256": hashes or {k: sha(v) for k, v in files.items()},
        "sources": {
            p.name: sha(p)
            for p in [
                Path(__file__),
                Path(ref.__file__),
                Path(tls.__file__),
                Path(__file__).with_name("m28_receipts.py"),
            ]
        },
        "profiles": PROFILES,
        "cases": expectations(),
        "contracts": [
            "Each HTTPS request has a unique numeric query key. One bodyless GET /verify plus original query per protected request. Original URI, method, host, scheme and address must match. No untrusted identity in Kubio auth requests.",
            "Exactly one application receipt per public or approved request. Original target, method and body, no credentials, matching opaque identity ordinals only. No POST replay. No denied dispatch.",
            "Absent or empty fields are omitted. Caddy may join duplicate values. Kubio rejects duplicate or oversize mappings with 502. A connection-nominated field must never reach the Kubio application.",
            "Caddy may send extra input or untrusted destinations to auth. Kubio drops them. Alias challenge additionally sent to Kubio only. Static response markers pass on Caddy only. Unknown host: Caddy empty 200, Kubio 404, no dispatch.",
            "Compare denial status, body, challenge, redirect and ordered cookies. Ignore Date, Server and transport framing. No approval body, credentials or arbitrary approval headers in response.",
            "H1 alternates sessions then revokes a live session. H2 auth calls overlap; release 5,3,1 based on client completion. Old SSE spans reload. V2 changes target, bad V3 leaves V2 active.",
            "Abort on any receipt count, association, secret, authority, authentication or isolation violation. No partial scoring.",
        ],
    }


def source(ports, profile, n):
    pairs = [k if k == v else f"{k}>{v}" for k, v in PROFILES[profile].items()]
    fields = ""
    if pairs:
        values = (
            "{\n" + "\n".join(pairs) + "\n}" if profile == "direct" else " ".join(pairs)
        )
        fields = "\n            copy_headers " + values
    body = f"""        forward_auth {IP}:{ports[f"auth{n}"]} {{
            uri /verify{fields}
        }}
        request_header -Authorization
        request_header -Cookie
        reverse_proxy {IP}:{ports["app"]}"""
    if profile in ("prefix", "exact"):
        matcher = "/private/*" if profile == "prefix" else "/private"
        remove = "\n".join(
            "                header_up -" + h for h in ["Authorization", "Cookie", *IDS]
        )
        body = f"""        handle {matcher} {{
            route {{
{body}
            }}
        }}
        handle {{
            reverse_proxy {IP}:{ports["app"]} {{
{remove}
            }}
        }}"""
    return ref.config(ports, body)


def convert(root, files, profile, ports, n, private):
    src = root / f"v{n}.Caddyfile"
    ref.stage(src, source(ports, profile, n))
    opts = ["--auth-input", "session", "--http-listen", f"{IP}:{ports['http']}"]
    report = {"input": sha(src)}
    captured = []
    for step in ["adapt", "validate"]:
        cmd = ref.command(
            root, files["C"], step, "--adapter", "caddyfile", "--config", src
        )
        captured.extend([cmd.stdout, cmd.stderr])
    cmd = ref.command(root, files["cli"], "inspect", src, "--format", "json", *opts)
    captured.extend([cmd.stdout, cmd.stderr])
    require(json.loads(cmd.stdout)["status"] == "ready", "inspect session")
    for suf, key in [("-repeat", "regenerated"), ("", "generated")]:
        cfg = root / f"v{n}{suf}.toml"
        detail = cfg.with_suffix(".json")
        cmd = ref.command(
            root,
            files["cli"],
            "convert",
            src,
            *opts,
            "--kubio",
            files["X"],
            "--out",
            cfg,
            "--report",
            detail,
        )
        captured.extend([cmd.stdout, cmd.stderr, detail.read_bytes()])
        require(
            all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in (cfg, detail))
            and json.loads(detail.read_bytes())["validation"] == "passed",
            "publish",
        )
        report[key] = sha(cfg)
        routes = tomllib.loads(cfg.read_text())["site"][0]["route"]
        require(
            len(routes) == 1 + int(profile in ("exact", "prefix"))
            and all(r["proxy"] == f"http://{IP}:{ports['app']}" for r in routes),
            "shared origin",
        )
        (policy,) = [r["forward_auth"] for r in routes if "forward_auth" in r]
        require(
            policy["url"] == f"http://{IP}:{ports[f'auth{n}']}/verify"
            and policy["strip_credentials"]
            and {
                k.lower(): v.lower() for k, v in policy.get("copy_headers", {}).items()
            }
            == {k.lower(): v.lower() for k, v in PROFILES[profile].items()},
            "forwarding contract",
        )
    cmd = ref.command(root, files["X"], "check", "-c", cfg)
    captured.extend([cmd.stdout, cmd.stderr])
    require(sha(src) == report["input"], "immutable source")
    report.update(
        mode="0600",
        checked=sha(cfg),
        report=sha(detail),
        secret_hits=hits(b"".join(captured), private),
    )
    return report


def aliases(headers):
    return sum(len(headers.get_all(h, [])) for h in ALIASES)


def payload(case):
    if case["method"] != "POST":
        return b""
    return (
        b"x" * (1024 * 1024 + 1) if case["kind"] == "large" else b"binary\x00order\xff"
    )


class Trial:
    def __init__(self, root, profile):
        self.root = root
        self.profile = profile
        self.cases = {
            k: c for k, c in expectations().items() if c["profile"] == profile
        }
        self.keys = {c["number"]: k for k, c in self.cases.items()}
        self.ports = {}
        self.private = []
        self.cookie = {}
        self.bearer = {}
        self.ids = {}
        for n in (1, 2):
            self.cookie[n] = "sid=" + self.token()
            self.bearer[n] = "Bearer " + self.token()
            self.ids[n] = [self.token(), self.token()]
        self.query = "probe"
        self.redirect = "/login?return=" + self.token()
        self.cookies = [
            "a=" + self.token() + "; HttpOnly",
            "b=" + self.token() + "; Secure",
        ]
        self.approved_body = self.token().encode()
        self.release = threading.Event()

    def token(self):
        value = secrets.token_hex(12)
        self.private.append(value)
        return value

    def target(self, c):
        suffix = "&test=a%20b%26c&x=1&x=2" if c["kind"] == "encoded" else ""
        return c["path"] + f"?rid={c['number']}&v={self.query}" + suffix

    def authority(self, c):
        if c["kind"] == "other":
            return "other.test"
        return HOST + ":" + str(self.ports["tls"]) if c["kind"] == "encoded" else HOST

    def values(self, c):
        pair = self.ids[c["slot"]]
        return (
            [v.ljust(n, "z") for v, n in zip(pair, c["sizes"], strict=True)]
            if c["sizes"]
            else pair
        )

    def headers(self, c):
        h = []
        if c["cookie"]:
            h.append(("Cookie", self.cookie[c["slot"]]))
        if c["authorization"]:
            h.append(("Authorization", self.bearer[c["slot"]]))
        if c["kind"] == "extra":
            h.append(("X-Additional", "present"))
        if c["kind"] in ("missing", "empty", "spoof") or c["public"]:
            for name in PROFILES[self.profile].values():
                h.extend([(name, "client"), (name.lower(), "duplicate")])
        if c["kind"] == "aliases" and self.arm == "X":
            h.extend((name, "client") for name in ALIASES)
        return h

    def handler(self, version):
        t = self

        class Receiver(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_GET(self):
                self.connection.settimeout(6)
                h = self.headers
                path = h["X-Forwarded-Uri"] if version else self.path
                number = int(parse_qs(urlsplit(path).query)["rid"][0])
                k = t.keys[number]
                c = t.cases[k]
                row = {
                    "case": k,
                    "number": number,
                    "start": clock(),
                    "port": self.server.server_port,
                    "peer_port": self.client_address[1],
                    "method": self.command,
                    "aliases": aliases(h),
                    "authorization": len(h.get_all("Authorization", [])),
                    "cookie": len(h.get_all("Cookie", [])),
                    "host_ok": h.get_all("Host") == [t.authority(c)],
                    "chunked": bool(h.get("Transfer-Encoding")),
                    "source": version,
                }
                t.run["auth" if version else "app"].append(row)
                body = self.rfile.read(int(h.get("Content-Length", "0")))
                row["bytes"] = len(body)
                if version:
                    t.authenticate(self, k, c, row)
                else:
                    t.dispatch(self, k, c, row, body)

            do_POST = do_HEAD = do_GET

        return Receiver

    def authenticate(self, http, k, c, row):
        h = http.headers
        slot = c["slot"]
        cookie_ok = h.get_all("Cookie", []) == (
            [self.cookie[slot]] if c["cookie"] else []
        )
        auth_ok = h.get_all("Authorization", []) == (
            [self.bearer[slot]] if c["authorization"] else []
        )
        row.update(
            path_ok=http.path == "/verify?" + urlsplit(self.target(c)).query,
            cookie_ok=cookie_ok,
            authorization_ok=auth_ok,
            identity=sum(len(h.get_all(name, [])) for name in IDS),
            extra=h.get_all("X-Additional") == ["present"],
            forwarded={
                field: h.get_all("X-Forwarded-" + field) == [want]
                for field, want in {
                    "Uri": self.target(c),
                    "Method": c["method"],
                    "Host": self.authority(c),
                    "Proto": "https",
                    "For": IP,
                }.items()
            },
        )
        if k in H2:
            self.ready.wait(4)
            if k != H2[-1]:
                require(self.gates[k].wait(4), "ordered parallel responses")
        generation = row["source"]
        session = next(
            (
                i
                for i in self.cookie
                if h["Cookie"] == self.cookie[i] or h["Authorization"] == self.bearer[i]
            ),
            0,
        )
        revoked = session == 1 and self.revoked
        code = 401 if not session or revoked else c["auth_status"]
        row.update(answer=clock(), status=code, session=session, revoked=revoked)
        http.send_response(code)
        body = b"denied"
        if 200 <= code < 300:
            kind = c["kind"]
            u, g = self.values(c)
            fields = (
                {USER: u, GROUP: g}
                if self.profile in ("reverse", "canonical")
                else {RU: u, RG: g}
            )
            if kind == "missing":
                fields = {}
            if kind == "empty":
                fields = {RU: "", RG: ""}
            if kind == "groups":
                fields.pop(RU)
            if kind == "user":
                fields.pop(RG)
            if kind == "hop":
                http.send_header("Connection", RU)
            for key, val in fields.items():
                http.send_header(key, val)
                if (key == RU and kind == "duplicate-user") or (
                    key == RG and kind == "duplicate-groups"
                ):
                    http.send_header(key.lower(), val)
            http.send_header("Set-Cookie", self.cookies[0])
            http.send_header("X-Approval", str(generation))
            body = b"" if code == 204 else self.approved_body
        elif code == 401:
            http.send_header("WWW-Authenticate", 'Bearer realm="session"')
        elif code == 302:
            http.send_header("Location", self.redirect)
            for value in self.cookies:
                http.send_header("Set-Cookie", value)
        self.respond(http, body)

    def dispatch(self, http, k, c, row, body):
        h = http.headers
        row.update(
            target_ok=http.path == self.target(c),
            body_ok=body == payload(c),
            approval=h.get("X-Approval") is not None or h.get("Set-Cookie") is not None,
            identities={},
        )
        for index, name in enumerate(IDS):
            for value in h.get_all(name, []):
                ident = -1
                for n in self.ids:
                    expected = self.values(c | {"slot": n})[index % 2]
                    if value in (
                        expected,
                        expected + "," + expected,
                        expected + ", " + expected,
                    ):
                        ident = n
                row["identities"].setdefault(name, []).append(ident)
        row["answer"] = clock()
        http.send_response(200)
        if c["channel"] == "sse":
            http.send_header("Content-Type", "text/event-stream")
            http.send_header("Content-Length", "18")
            http.end_headers()
            http.wfile.write(b"data: 1\n\n")
            require(self.release.wait(5), "SSE release")
            http.wfile.write(b"data: 2\n\n")
        else:
            if c["kind"] == "echo":
                for name in IDS + ALIASES:
                    http.send_header(name, "response-marker")
            self.respond(http, b"OK")

    @staticmethod
    def respond(http, body):
        http.send_header("Content-Length", str(len(body)))
        http.end_headers()
        if http.command != "HEAD":
            http.wfile.write(body)

    def connect(self, proto="http/1.1"):
        sock = tls.tls(self.ports["tls"], HOST, self.root / "ca.pem", proto)
        sock.settimeout(6)
        return sock

    def begin(self, k, sock):
        c = self.cases[k]
        self.run["clients"][k] = {
            "start": clock(),
            "number": c["number"],
            "alpn": sock.selected_alpn_protocol(),
            "port": sock.getsockname()[1],
            "alias_count": len(ALIASES)
            if c["kind"] == "aliases" and self.arm == "X"
            else 0,
        }
        return c

    def finish(self, k, status, headers, body):
        def fields(key):
            return [value for name, value in headers if name.lower() == key.lower()]

        # Location and cookies carry opaque material only on a planned login
        # response. Compare those bytes locally; do not persist any values.
        challenge = ['Bearer realm="session"'] if status == 401 else []
        visible = [
            (name, val)
            for name, val in headers
            if name.lower() not in ("location", "set-cookie")
        ]
        self.run["clients"][k].update(
            end=clock(),
            status=status,
            challenge_ok=fields("WWW-Authenticate") == challenge,
            location_ok=fields("Location")
            == ([self.redirect] if status == 302 else []),
            cookies_ok=fields("Set-Cookie") == (self.cookies if status == 302 else []),
            set_cookie_count=len(fields("Set-Cookie")),
            secret_hits=hits(repr(visible).encode() + body, self.private),
            exposure=sum(
                len(fields(name)) for name in ("Authorization", "Cookie", "X-Approval")
            ),
            markers=sum(len(fields(name)) for name in IDS + ALIASES),
            body={
                b"": "empty",
                b"OK": "ok",
                b"denied": "denied",
                b"data: 1\n\ndata: 2\n\n": "sse",
            }.get(body, "other"),
        )

    def h1(self, k, sock):
        c = self.begin(k, sock)
        body = payload(c)
        fields = [("Host", self.authority(c)), *self.headers(c)]
        if body:
            fields.append(("Content-Length", str(len(body))))
        req = (
            f"{c['method']} {self.target(c)} HTTP/1.1\r\n"
            + "".join(f"{k}: {v}\r\n" for k, v in fields)
            + "\r\n"
        )
        sock.sendall(req.encode() + body)
        res = http.client.HTTPResponse(sock, method=c["method"])
        res.begin()
        if c["channel"] == "sse":
            first = res.read(9)
            require(first == b"data: 1\n\n", "SSE first")
            self.run["clients"][k]["first"] = clock()

            def finish():
                self.release.set()
                with res:
                    self.finish(k, res.status, res.getheaders(), first + res.read())

            self.close_sse = finish
        else:
            with res:
                self.finish(k, res.status, res.getheaders(), res.read())

    def h2(self):
        self.ready = threading.Barrier(len(H2))
        self.gates = {key: threading.Event() for key in H2}
        with self.connect("h2") as sock:
            conn = h2.connection.H2Connection()
            conn.initiate_connection()
            pending = {}
            for i, key in enumerate(H2):
                stream = i * 2 + 1
                c = self.begin(key, sock)
                self.run["clients"][key]["stream"] = stream
                pending[stream] = (key, [], bytearray())
                conn.send_headers(
                    stream,
                    [
                        (":method", c["method"]),
                        (":scheme", "https"),
                        (":authority", self.authority(c)),
                        (":path", self.target(c)),
                        *((k.lower(), v) for k, v in self.headers(c)),
                    ],
                    end_stream=True,
                )
            sock.sendall(conn.data_to_send())
            while pending:
                data = sock.recv(65536)
                require(data, "lost parallel connection")
                for event in conn.receive_data(data):
                    if isinstance(event, h2.events.ResponseReceived):
                        pending[event.stream_id][1].extend(
                            (k.decode(), v.decode()) for k, v in event.headers
                        )
                    if isinstance(event, h2.events.DataReceived):
                        pending[event.stream_id][2].extend(event.data)
                    if isinstance(event, h2.events.StreamEnded):
                        key, headers, body = pending.pop(event.stream_id)
                        self.finish(
                            key, int(dict(headers)[":status"]), headers, bytes(body)
                        )
                        if pending:
                            self.gates[H2[len(pending) - 1]].set()
                if data := conn.data_to_send():
                    sock.sendall(data)

    def exercise(self, activate):
        with contextlib.ExitStack() as stack:
            keep = None
            for key, c in self.cases.items():
                if key == "v2-new-target":
                    activate(2)
                    self.close_sse()
                if key == "rejected-v3":
                    activate(3)
                if key == "revoked-on-h1":
                    self.revoked = True
                if c["channel"] == "h2":
                    if key == H2[0]:
                        self.h2()
                elif c["channel"] == "h1":
                    if keep is None:
                        keep = stack.enter_context(self.connect())
                    self.h1(key, keep)
                elif c["channel"] == "sse":
                    self.h1(key, stack.enter_context(self.connect()))
                else:
                    with self.connect() as sock:
                        self.h1(key, sock)

    def trial(self, binary, arm, run):
        self.run = run
        self.arm = arm
        self.revoked = False
        self.release.clear()
        run.update(auth=[], app=[], clients={}, activations={})
        caddy = arm == "C"
        root = self.root
        path = root / ("Caddyfile" if caddy else "kubio.toml")
        commands = ["--config" if caddy else "-c", path.name]
        admin = ["--address", f"{IP}:{self.ports['admin']}"] if caddy else []

        def status():
            raw = json.loads(
                ref.command(root, binary, "status", "-c", path.name).stdout
            )
            return {
                k: raw[k]
                for k in [
                    "generation",
                    "retired_generations",
                    "active_requests",
                    "upstream_in_use",
                    "upstream_waiting",
                    "reload_failure_total",
                ]
            }

        def activate(n):
            if n == 3:
                src = root / "rejected"
                # A separate invalid candidate. Never edit either generated file.
                ref.stage(
                    src,
                    "{\n unsupported_test_option\n}\n"
                    if caddy
                    else f"""[[site]]
host="{HOST}"
tls={{cert="leaf.pem", key="leaf.key"}}
[[site.route]]
proxy="http://{IP}:{self.ports["app"]}"
[site.route.forward_auth]
url="http://{IP}:{self.ports["auth2"]}/verify"
strip_credentials=true
copy_headers={{Remote-User="Authorization"}}
""",
                )
            else:
                src = root / (f"v{n}.Caddyfile" if caddy else f"v{n}.toml")
            src.replace(path)
            row = run["activations"][str(n)] = {"start": clock(), "sha256": sha(path)}
            if n > 1:
                cmd = ref.command(root, binary, "reload", *commands, *admin, ok=n != 3)
                row.update(
                    rejected=bool(cmd.returncode),
                    secret_hits=hits(cmd.stdout + cmd.stderr, self.private),
                )
            row["end"] = clock()
            if not caddy and n > 1:
                row["status"] = status()

        activate(1)
        with ref.process(root, [binary, "run", *commands], run, self.private) as child:

            def ready():
                require(child.poll() is None, "proxy startup")
                with self.connect() as sock:
                    return sock.version()

            run["tls"] = tls.wait_for(ready, 3)
            try:
                self.exercise(activate)
                if not caddy:

                    def idle():
                        s = status()
                        return (
                            s
                            if not any(
                                v
                                for k, v in s.items()
                                if k not in ("generation", "reload_failure_total")
                            )
                            else None
                        )

                    run["idle"] = tls.wait_for(idle, 2)
            finally:
                self.release.set()

    def execute(self, files, record):
        tls.openssl(self.root)
        record["cert_sha256"] = sha(self.root / "leaf.pem")
        with (
            ref.web(self.handler(1)) as v1,
            ref.web(self.handler(2)) as v2,
            ref.web(self.handler(0)) as app,
        ):
            self.ports.update(auth1=v1, auth2=v2, app=app)
            self.ports.update(zip(["admin", "http", "tls"], tls.ports(3), strict=True))
            record["ports"] = self.ports
            record["configs"] = [
                convert(self.root, files, self.profile, self.ports, n, self.private)
                for n in ([1, 2] if self.profile == "session" else [1])
            ]
            for arm in "CX":
                record[arm] = {}
                self.trial(files[arm], arm, record[arm])


def execute(files, path, seal):
    start = time.monotonic()
    ledger = {"seal": sha(seal), "runs": {}, "complete": False}
    private = []
    old = os.umask(0o077)

    def expired(*_):
        raise TimeoutError("deadline")

    handler = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, CAP - 6)
    try:
        for name in PROFILES:
            with tempfile.TemporaryDirectory(
                dir=os.environ["KUBIO_WORK"], prefix="f."
            ) as tmp:
                t = Trial(Path(tmp), name)
                private.extend(t.private)
                record = ledger["runs"][name] = {}
                t.execute(files, record)
        ledger["complete"] = True
    except BaseException as e:  # noqa: BLE001 - redact exceptions on all exits
        # Do not forward request material in exception strings.
        pos = e.__traceback__
        locations = []
        while pos:
            locations.append(
                [Path(pos.tb_frame.f_code.co_filename).name, pos.tb_lineno]
            )
            pos = pos.tb_next
        ledger["stopped"] = {"type": type(e).__name__, "stack": locations}
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, handler)
        os.umask(old)
        ledger["elapsed_s"] = round(time.monotonic() - start, 5)
        ledger["secret_hits"] = hits(
            json.dumps(ledger).encode() + seal.read_bytes(), private
        )
        if ledger["secret_hits"]:
            ledger = {"complete": False, "secret_hits": ledger["secret_hits"]}
        ref.stage(path, json.dumps(ledger, indent=2) + "\n")


def audit(path):
    from m28_receipts import replay

    seal = path.with_suffix(".plan.json")
    sealed = json.loads(seal.read_bytes())
    raw = json.loads(path.read_bytes())
    files = {k: Path(v) for k, v in sealed["executables"].items()}
    require(
        set(files) == {"C", "X", "cli"}
        and sealed == plan(files, sealed["sha256"])
        and sealed["sha256"]["C"] == ref.PIN
        and raw["seal"] == sha(seal),
        "sealed plan",
    )
    require(
        raw["complete"] and 0 < raw["elapsed_s"] < CAP and not raw["secret_hits"],
        "incomplete or unsafe run",
    )
    return replay(sealed, raw)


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
            "Caddy pin and fresh output",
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
