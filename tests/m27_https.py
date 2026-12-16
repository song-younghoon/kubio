"""Compare generated Kubio configurations and Caddy on disposable loopback TLS.

Seal the plan with --dry-run before each run. --audit needs no executable or network.
Only account ordinals and equality outcomes leave the temporary test directory.
"""

import argparse
import contextlib
import ctypes
import hashlib
import http.client
import http.server
import json
import os
import secrets
import signal
import ssl
import stat
import tempfile
import threading
import time
import tomllib
from pathlib import Path

import h2.connection
import h2.errors
import h2.events
import m27_reference as ref
from m27_reference import CADDY, HOST, IP, USER, hits, require, sha

import tls

BODY = b"same-method-and-bytes"
CAP = 80
ALIASES = ("x_authenticated_user", "x-authenticated_user", "x_authenticated-user")
# Every case ID is a distinct behavior. Credentials below are references to
# ephemeral test slots. 1r has the same login name as 1 with a new password.
PROFILES = {
    "default": {
        "algorithm": "bcrypt",
        "realm": "restricted",
        "directive": "basic_auth",
        "identity": False,
        "generations": [["1"]],
    },
    "legacy": {
        "algorithm": "argon2id",
        "realm": "kubio",
        "directive": "basic_auth argon2id kubio",
        "identity": False,
        "generations": [["1"]],
    },
    "mixed": {
        "algorithm": "argon2id",
        "realm": "restricted",
        "directive": "basic_auth argon2id",
        "identity": True,
        "generations": [["1", "2"]],
    },
    "exact": {
        "algorithm": "bcrypt",
        "realm": "staff",
        "directive": "basic_auth bcrypt staff",
        "identity": True,
        "generations": [["1"]],
    },
    "variants": {
        "algorithm": "bcrypt",
        "realm": "restricted",
        "directive": "basic_auth bcrypt",
        "identity": True,
        "generations": [["1", "2", "3"]],
    },
    "team": {
        "algorithm": "bcrypt",
        "realm": "team",
        "directive": "basic_auth bcrypt team",
        "identity": True,
        "generations": [["1", "2"], ["1r", "3"]],
    },
}


def contract(
    profile,
    name,
    credential,
    status,
    account=None,
    *,
    path="/gateway?q=a%20b",
    public=False,
    method="GET",
    channel="fresh",
    v=1,
    alias=False,
    hop=False,
):
    # Explicit expected outcomes, independent of Caddy adapters and server source.
    if isinstance(status, int):
        status = {"C": status, "X": status}
    return (
        name,
        {
            "profile": profile,
            "credential": credential,
            "status": status,
            "account": account,
            "path": path,
            "public": public,
            "method": method,
            "channel": channel,
            "generation": v,
            "other_host": alias,
            "hop": hop,
        },
    )


def expectations():
    diff = {"C": 200, "X": 401}
    # A graceful reload can close Caddy sessions. Kubio loads its request
    # generation independently of the connection and must reject on that session.
    old = {"C": "closed_or_401", "X": 401}
    return dict(
        [
            contract("default", "default-challenge", None, 401),
            contract("default", "ascii-71-prefix", "short", 401),
            contract("default", "ascii-72-no-id", "1", 200),
            contract("default", "ascii-73-prefix-limit", "long", diff),
            contract("legacy", "legacy-challenge", None, 401),
            contract("legacy", "legacy-long-password", "1", 200),
            contract("legacy", "legacy-wrong", "wrong", 401),
            contract("mixed", "public-exact", None, 200, path="/private", public=True),
            contract(
                "mixed", "public-sibling", "1", 200, path="/privately", public=True
            ),
            contract("mixed", "public-fallback", None, 200, path="/", public=True),
            contract("mixed", "protected-slash", None, 401, path="/private/"),
            contract("mixed", "protected-uppercase", None, 401, path="/PRIVATE/x"),
            contract(
                "mixed", "protected-query", "1", 200, 1, path="/private/x?x=1&y=2"
            ),
            contract(
                "mixed", "protected-post", "2", 200, 2, path="/PRIVATE/X", method="POST"
            ),
            contract("mixed", "protected-mismatch", "cross", 401, path="/private/x"),
            contract("mixed", "protected-unknown", "unknown", 401, path="/private/x"),
            contract(
                "mixed",
                "unknown-host",
                "1",
                {"C": 200, "X": 404},
                path="/private/x",
                alias=True,
            ),
            contract("exact", "exact-deny", None, 401, path="/private"),
            contract("exact", "exact-case-deny", None, 401, path="/pRiVaTe"),
            contract("exact", "exact-query-allow", "1", 200, 1, path="/private?list=1"),
            contract(
                "exact",
                "exact-trailing-slash",
                None,
                200,
                path="/private/",
                public=True,
            ),
            contract(
                "exact", "exact-descendant", "1", 200, path="/private/x", public=True
            ),
            contract("variants", "cost14", "1", 200, 1),
            contract("variants", "variant-2b", "2", 200, 2),
            contract("variants", "variant-2y", "3", 200, 3),
            contract("variants", "explicit-bcrypt-default-realm", None, 401),
            contract("team", "team-challenge", None, 401),
            contract("team", "invalid-password", "wrong", 401),
            contract("team", "unknown-account", "unknown", 401),
            contract("team", "cross-account", "cross", 401),
            contract("team", "utf8-71-prefix", "short", 401),
            contract("team", "utf8-73-prefix-limit", "long", diff, 1),
            contract("team", "hop-by-hop", "2", 200, 2, hop=True),
            contract("team", "utf8-72-first", "1", 200, 1, channel="h1"),
            contract(
                "team", "alternate-post", "2", 200, 2, channel="h1", method="POST"
            ),
            contract("team", "alternate-return", "1", 200, 1, channel="h1"),
            contract("team", "h2-1", "1", 200, 1, channel="h2"),
            contract("team", "h2-2", "2", 200, 2, channel="h2"),
            contract(
                "team", "sse-v1-after-v2", "2", 200, 2, path="/events", channel="sse"
            ),
            contract("team", "reuse-h1-deleted", "2", old, channel="h1", v=2),
            contract("team", "reuse-h2-rotated", "1", old, channel="h2", v=2),
            contract("team", "fresh-deleted", "2", 401, v=2),
            contract("team", "fresh-rotated-old", "1", 401, v=2),
            contract("team", "fresh-rotated-new", "1r", 200, 1, v=2),
            contract("team", "fresh-added", "3", 200, 3, v=2),
            contract("team", "invalid-keeps-denial", "2", 401, v=3),
            contract("team", "invalid-keeps-login", "1r", 200, 1, v=3),
        ]
    )


def plan(files, hashes=None):
    return {
        "schema": "m27-https-1",
        "cap_s": CAP,
        "estimate_s": {"setup": 9, "conversion": 8, "interaction": 23, "cleanup": 4},
        "executables": {k: str(v) for k, v in files.items()},
        "sha256": hashes or {k: sha(v) for k, v in files.items()},
        "source_sha256": {
            p.name: sha(p)
            for p in [Path(__file__), Path(ref.__file__), Path(tls.__file__)]
        },
        "profiles": PROFILES,
        "cases": expectations(),
        "conditions": [
            "One account ID per protected dispatch when enabled. All other requests carry no ID. Duplicate forged client IDs in every case.",
            "Extra Kubio-only header hardening probe on every request: all three underscore variants sent simultaneously; none allowed at origin. Caddy requests receive only duplicate standard ID fields.",
            "No Authorization at either origin, no ID or credentials returned to clients.",
            "401 with exact challenge and no receipt. 200 has exactly one matching receipt, except unmatched Host on Caddy.",
            "One TLS h1 connection alternates accounts. Parallel h2 stream 1 and 3 receipts must overlap on one TLS connection.",
            "SSE of deleted account starts before v2 and finishes afterwards. Subsequent requests see v2. Invalid v3 must not replace it.",
            "Private files only, no secret leakage to logs, CLI outputs, report or ledger. Check, regeneration and activation bytes equal.",
        ],
        "limitations": [
            "Count <=72 bcrypt byte semantics as migration scope. Longer input with a matching 72-byte prefix expected to pass Caddy but fail Kubio.",
            "Unmatched Host has empty 200 at Caddy and 404 at Kubio. Neither may dispatch.",
            "Caddy may drain held connections. No client retries. Date, server, transport framing, socket ports, timing and request IDs excluded.",
            "New v3 is a separate invalid candidate. No hand edits to either converted v1 or v2.",
        ],
    }


def alternate_hash(variant, password):
    # Test-only system libxcrypt generates native 2b/2y specimens. No patching
    # algorithm tags on hashes and no dependency in the zipapp or server.
    lib = ctypes.CDLL("libcrypt.so.1")
    lib.crypt_gensalt.argtypes = [
        ctypes.c_char_p,
        ctypes.c_ulong,
        ctypes.c_char_p,
        ctypes.c_int,
    ]
    lib.crypt_gensalt.restype = ctypes.c_char_p
    lib.crypt.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    lib.crypt.restype = ctypes.c_char_p
    salt = lib.crypt_gensalt(variant, 10, os.urandom(16), 16)
    require(salt and salt.startswith(variant), "variant salt")
    digest = lib.crypt(password, salt)
    require(digest and digest.startswith(variant) and len(digest) == 60, "variant hash")
    return digest.decode()


class Accounts:
    def __init__(self, root, profile, artifacts):
        p = PROFILES[profile]
        self.profile = profile
        self.secrets = []
        self.slots = {}
        self.names = {}
        records = {}
        for group in p["generations"]:
            for slot in group:
                number = int(slot[0])
                if number not in self.names:
                    self.names[number] = "Aa" + secrets.token_hex(12)
                name = self.names[number]
                password = secrets.token_hex(18).encode()
                if slot == "1":
                    if profile == "default":
                        password = secrets.token_hex(36).encode()
                    if profile == "team":
                        password = "봄".encode() + secrets.token_hex(35).encode()[:69]
                    if profile == "legacy":
                        password = secrets.token_hex(40).encode()
                if profile == "variants" and number != 1:
                    digest = alternate_hash({2: b"$2b$", 3: b"$2y$"}[number], password)
                    source = "libcrypt.so.1"
                else:
                    digest = ref.hasher(
                        root,
                        p["algorithm"],
                        password,
                        14 if profile == "variants" else 10,
                    )
                    source = "caddy stdin"
                records[slot] = {
                    "ordinal": number,
                    "source": source,
                    "bytes": len(password),
                    "variant": digest.split("$")[1],
                    "cost": int(digest[4:6]) if p["algorithm"] == "bcrypt" else None,
                }
                self.slots[slot] = (name, password, digest)
                self.secrets.extend([name, password, digest])
        artifacts["credentials"] = records
        for key in ["unknown", "wrong", "cross", "long", "short"]:
            name, password, _ = self.slots["1"]
            if key == "unknown":
                name = name.swapcase()
            if key == "cross" and "2" in self.slots:
                password = self.slots["2"][1]
            if key in ("wrong", "long"):
                password += b"!"
                if key == "wrong":
                    password = b"!!" + password[:15]
            if key == "short":
                password = password[:-1]
            self.slots[key] = (name, password, None)
            self.secrets.extend([name, password])

    def headers(self, k, c):
        result = [
            ("X-Case", k),
            (USER, "forged"),
            (USER.lower(), "duplicate"),
            ("X-Generation", "forged"),
        ]
        if c["credential"]:
            name, pw, _ = self.slots[c["credential"]]
            value = ref.token(name, pw)
            self.secrets.append(value.split(" ")[1])
            result.append(("Authorization", value))
        if c["hop"]:
            result.append(("Connection", USER))
        return result

    def source(self, ports, generation):
        p = PROFILES[self.profile]
        rows = "\n".join(
            f"            {self.slots[s][0]} {self.slots[s][2]}"
            for s in p["generations"][generation - 1]
        )
        identity = f"{USER} {{http.auth.user.id}}" if p["identity"] else "-" + USER
        body = f"""        {p["directive"]} {{
{rows}
        }}
        request_header -Authorization
        request_header X-Generation v{generation}
        reverse_proxy {IP}:{ports["protected"]} {{
            header_up {identity}
        }}"""
        if self.profile in ("mixed", "exact"):
            match = "/private/*" if self.profile == "mixed" else "/private"
            body = f"""        handle {match} {{
{body}
        }}
        handle {{
            reverse_proxy {IP}:{ports["public"]} {{
                header_up -Authorization
                header_up -{USER}
            }}
        }}"""
        return ref.config(ports, body)

    def verify(self, path, generation):
        toml = tomllib.loads(path.read_text())
        (policy,) = [
            route["basic_auth"]
            for route in toml["site"][0]["route"]
            if "basic_auth" in route
        ]
        p = PROFILES[self.profile]
        entries = policy.get("users", [policy])
        received = {entry["user"]: entry["hash"] for entry in entries}
        expected = {
            self.slots[s][0]: self.slots[s][2] for s in p["generations"][generation - 1]
        }
        require(
            received == expected and len(entries) == len(expected), "hash preservation"
        )
        require(
            policy.get("algorithm", "argon2id") == p["algorithm"]
            and policy.get("realm", "kubio") == p["realm"],
            "realm and algorithm",
        )
        require(
            policy.get("user_header", "").lower()
            == (USER.lower() if p["identity"] else ""),
            "user header",
        )


def convert(root, files, ports, accounts, n):
    base = f"v{n}"
    source = root / f"{base}.Caddyfile"
    ref.stage(source, accounts.source(ports, n))
    record = {"input_sha256": sha(source)}
    opts = ["--http-listen", f"{IP}:{ports['http']}"]
    check = ref.command(
        root, files["cli"], "inspect", source, "--format", "json", *opts
    )
    require(json.loads(check.stdout)["status"] == "ready", "inspect")
    record["inspect_sha256"] = hashlib.sha256(check.stdout).hexdigest()

    def summary(raw):
        (item,) = [i for i in json.loads(raw)["items"] if i.get("auth")]
        return item["auth"]

    record["summary"] = summary(check.stdout)
    captured = [check.stdout, check.stderr]
    for suffix in ["", "-copy"]:
        out = root / (base + suffix + ".toml")
        report = out.with_suffix(".json")
        c = ref.command(
            root,
            files["cli"],
            "convert",
            source,
            "--kubio",
            files["X"],
            "--out",
            out,
            "--report",
            report,
            *opts,
        )
        captured.extend([c.stdout, c.stderr, report.read_bytes()])
        require(
            all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in (out, report)),
            "output mode",
        )
        require(
            json.loads(report.read_bytes())["validation"] == "passed"
            and summary(report.read_bytes()) == record["summary"],
            "validation",
        )
        accounts.verify(out, n)
        record["repeat_sha256" if suffix else "generated_sha256"] = sha(out)
    generated = root / f"{base}.toml"
    checked = ref.command(root, files["X"], "check", "-c", generated)
    captured.extend([checked.stdout, checked.stderr])
    record.update(
        checked_sha256=sha(generated),
        mode="0600",
        hashes_equal=True,
        report_sha256=sha(generated.with_suffix(".json")),
        secret_hits=hits(b"".join(captured), accounts.secrets),
    )
    require(sha(source) == record["input_sha256"], "input untouched")
    return record


def clock():
    return time.monotonic_ns()


class Probe:
    def __init__(self, accounts, ports, root):
        self.accounts = accounts
        self.ports = ports
        self.root = root
        self.cases = {
            k: c for k, c in expectations().items() if c["profile"] == accounts.profile
        }
        self.release = threading.Event()
        self.both = threading.Barrier(2, timeout=3)
        self.keys = {v: k for k, v in accounts.names.items()}

    def handler(self, public):
        trial = self

        class HTTP(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.connection.settimeout(5)
                cid = self.headers["X-Case"]
                require(cid in trial.cases, "case ID")
                ids = self.headers.get_all(USER, [])
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                c = trial.cases[cid]
                row = {
                    "case": cid,
                    "at": clock(),
                    "public": public,
                    "credential": len(self.headers.get_all("Authorization", [])),
                    "alias_fields": sum(
                        len(self.headers.get_all(alias, [])) for alias in ALIASES
                    ),
                    "identity": [trial.keys.get(v, -1) for v in ids],
                    "path_ok": self.path == c["path"],
                    "method_ok": self.command == c["method"],
                    "body_ok": body == (BODY if self.command == "POST" else b""),
                    "generation": next(
                        (
                            n
                            for n in [1, 2]
                            if self.headers.get_all("X-Generation") == [f"v{n}"]
                        ),
                        None,
                    ),
                }
                trial.run["receipts"].append(row)
                if cid in ("h2-1", "h2-2"):
                    trial.both.wait()
                row["answer"] = clock()
                self.send_response(200)
                if c["channel"] == "sse":
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", "18")
                    self.end_headers()
                    self.wfile.write(b"data: 1\n\n")
                    if trial.release.wait(timeout=6):
                        self.wfile.write(b"data: 2\n\n")
                else:
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"OK")

            do_POST = do_GET

        return HTTP

    def connect(self, proto="http/1.1"):
        sock = tls.tls(self.ports["tls"], HOST, self.root / "ca.pem", proto)
        sock.settimeout(6)
        return sock

    def begin(self, k, sock):
        c = self.cases[k]
        row = self.run["clients"][k] = {
            "start": clock(),
            "channel": c["channel"],
            "local_port": sock.getsockname()[1],
            "alpn": sock.selected_alpn_protocol(),
        }
        headers = self.accounts.headers(k, c)
        aliases = ALIASES if self.arm == "X" else ()
        headers.extend((alias, "untrusted") for alias in aliases)
        row["alias_probes"] = len(aliases)
        return row, headers

    def finish(self, k, status, headers, body):
        challenges = [v for h, v in headers if h.lower() == "www-authenticate"]
        expected = 'Basic realm="' + PROFILES[self.accounts.profile]["realm"] + '"'
        self.run["clients"][k].update(
            end=clock(),
            status=status,
            challenge="exact"
            if challenges == [expected]
            else ("other" if challenges else "none"),
            response_secret_hits=hits(
                repr(headers).encode() + body, self.accounts.secrets
            ),
            id_fields=sum(
                h.lower() in ("authorization", USER.lower()) for h, _ in headers
            ),
            body={b"": "empty", b"OK": "ok", b"data: 1\n\ndata: 2\n\n": "sse"}.get(
                body, "other"
            ),
        )

    def h1(self, stack, sock, k):
        c = self.cases[k]
        row, headers = self.begin(k, sock)
        body = BODY if c["method"] == "POST" else b""
        host = "else.test" if c["other_host"] else HOST
        response = stack.enter_context(
            ref.request(sock, c["path"], headers, body, host, c["method"])
        )
        if c["channel"] == "sse":
            first = response.read(9)
            require(first == b"data: 1\n\n", "first SSE")
            row["first"] = clock()

            def finish():
                self.release.set()
                self.finish(
                    k, response.status, response.getheaders(), first + response.read()
                )

            self.sse = finish
        else:
            self.finish(k, response.status, response.getheaders(), response.read())

    def h2(self, sock, streams):
        conn = self.conn
        responses = {}
        for num, k in streams.items():
            row, headers = self.begin(k, sock)
            row["stream"] = num
            conn.send_headers(
                num,
                [
                    (":method", "GET"),
                    (":scheme", "https"),
                    (":authority", HOST),
                    (":path", self.cases[k]["path"]),
                    *((h.lower(), v) for h, v in headers),
                ],
                end_stream=True,
            )
            responses[num] = [[], bytearray()]
        sock.sendall(conn.data_to_send())
        while responses:
            data = sock.recv(65536)
            if not data:
                raise EOFError
            for e in conn.receive_data(data):
                if isinstance(e, h2.events.ResponseReceived):
                    responses[e.stream_id][0] = [
                        (h.decode(), v.decode()) for h, v in e.headers
                    ]
                elif isinstance(e, h2.events.DataReceived):
                    responses[e.stream_id][1].extend(e.data)
                elif isinstance(e, h2.events.StreamEnded):
                    fields, body = responses.pop(e.stream_id)
                    self.finish(
                        streams[e.stream_id],
                        int(dict(fields)[":status"]),
                        fields,
                        bytes(body),
                    )
                elif isinstance(e, h2.events.ConnectionTerminated):
                    require(
                        e.error_code == h2.errors.ErrorCodes.NO_ERROR, "GOAWAY error"
                    )
                    if responses:
                        raise EOFError
            if pending := conn.data_to_send():
                sock.sendall(pending)

    def exercise(self, arm, activate):
        with contextlib.ExitStack() as stack:
            for k, c in self.cases.items():
                if c["generation"] != 1:
                    continue
                if c["channel"] == "h1":
                    if k == "utf8-72-first":
                        keep = stack.enter_context(self.connect())
                    self.h1(stack, keep, k)
                elif c["channel"] == "h2":
                    if k == "h2-1":
                        mux = stack.enter_context(self.connect("h2"))
                        self.conn = h2.connection.H2Connection()
                        self.conn.initiate_connection()
                        self.h2(mux, {1: k, 3: "h2-2"})
                elif c["channel"] == "sse":
                    self.h1(stack, stack.enter_context(self.connect()), k)
                else:
                    with self.connect() as sock:
                        self.h1(stack, sock, k)
            if self.accounts.profile != "team":
                return
            activate(2)
            self.sse()
            for k, call in [
                ("reuse-h1-deleted", lambda: self.h1(stack, keep, "reuse-h1-deleted")),
                ("reuse-h2-rotated", lambda: self.h2(mux, {5: "reuse-h2-rotated"})),
            ]:
                try:
                    call()
                except (
                    EOFError,
                    ConnectionError,
                    http.client.RemoteDisconnected,
                    ssl.SSLEOFError,
                ):
                    require(
                        arm == "C", "Kubio unexpectedly closed retained TLS session"
                    )
                    self.run["clients"][k].update(end=clock(), status="closed")
            for version in [2, 3]:
                if version == 3:
                    activate(3)
                for k, c in self.cases.items():
                    if c["generation"] == version and c["channel"] == "fresh":
                        with self.connect() as sock:
                            self.h1(stack, sock, k)

    def trial(self, binary, arm, record):
        root = self.root
        self.arm = arm
        self.run = record
        self.release.clear()
        record.update(receipts=[], clients={}, activations={})
        reference = arm == "C"
        path = root / ("Caddyfile" if reference else "kubio.toml")
        args = ["--config" if reference else "-c", path.name]
        admin = ["--address", f"{IP}:{self.ports['admin']}"] if reference else []

        def status():
            data = json.loads(
                ref.command(root, binary, "status", "-c", path.name).stdout
            )
            return {
                key: data[key]
                for key in [
                    "generation",
                    "active_requests",
                    "retired_generations",
                    "upstream_in_use",
                    "upstream_waiting",
                    "auth_jobs_active",
                    "reload_failure_total",
                ]
            }

        def activate(n):
            if n == 3:
                # A separate deliberately invalid candidate, never alter CLI output.
                bad = root / "invalid"
                ref.stage(
                    bad,
                    "{\n unsupported_test_option\n}\n"
                    if reference
                    else "[[site]]\nhost='manual.test'\n[[site.route]]\nrespond={status=200}\n[site.route.basic_auth]\nalgorithm='bcrypt'\nusers=[]\n",
                )
                bad.replace(path)
            else:
                source = root / (f"v{n}.Caddyfile" if reference else f"v{n}.toml")
                source.replace(path)
            row = record["activations"][str(n)] = {
                "start": clock(),
                "sha256": sha(path),
            }
            if n > 1:
                result = ref.command(root, binary, "reload", *args, *admin, ok=n != 3)
                row["rejected"] = result.returncode != 0
                row["command_secret_hits"] = hits(
                    result.stdout + result.stderr, self.accounts.secrets
                )
            row["end"] = clock()
            if not reference and n > 1:
                row["status"] = status()

        activate(1)
        with ref.process(
            root, [binary, "run", *args], record, self.accounts.secrets
        ) as child:
            try:

                def ready():
                    require(child.poll() is None, "startup")
                    with self.connect() as sock:
                        return sock.version()

                record["tls"] = tls.wait_for(ready, 2)
                if not reference:
                    record["initial"] = status()
                self.exercise(arm, activate)
                if not reference:

                    def settled():
                        data = status()
                        return (
                            data
                            if not any(
                                data[k]
                                for k in data
                                if k not in ("generation", "reload_failure_total")
                            )
                            else None
                        )

                    record["idle"] = tls.wait_for(settled, 2)
            finally:
                self.release.set()

    def execute(self, files, record):
        with (
            ref.web(self.handler(False)) as protected,
            ref.web(self.handler(True)) as public,
        ):
            self.ports.update(protected=protected, public=public)
            record["configs"] = [
                convert(self.root, files, self.ports, self.accounts, n)
                for n in range(
                    1, len(PROFILES[self.accounts.profile]["generations"]) + 1
                )
            ]
            for arm in "CX":
                record[arm] = {}
                self.trial(files[arm], arm, record[arm])


def execute(files, output, seal):
    start = time.monotonic()
    ledger = {"plan_sha256": sha(seal), "runs": {}, "complete": False}
    private = []
    previous = os.umask(0o077)

    def expired(*_):
        raise TimeoutError("trial deadline")

    handler = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, CAP - 6)
    try:
        for profile in PROFILES:
            with tempfile.TemporaryDirectory(
                dir=os.environ["KUBIO_WORK"], prefix="a."
            ) as tmp:
                root = Path(tmp)
                tls.openssl(root)
                ports = dict(zip(["admin", "http", "tls"], tls.ports(3), strict=True))
                record = ledger["runs"][profile] = {
                    "ports": ports,
                    "ca_sha256": sha(root / "ca.pem"),
                }
                accounts = Accounts(root, profile, record)
                try:
                    Probe(accounts, ports, root).execute(files, record)
                finally:
                    private.extend(accounts.secrets)
        ledger["complete"] = True
    except BaseException as e:  # noqa: BLE001 - prevent exception text from disclosing test material
        # Do not forward exception text. A class and line number are sufficient
        # to reproduce with the source and the non-sensitive stage ledger.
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
        os.umask(previous)
        ledger["elapsed_s"] = round(time.monotonic() - start, 5)
        ledger["secret_hits"] = hits(
            json.dumps(ledger).encode() + seal.read_bytes(), private
        )
        if ledger["secret_hits"]:
            ledger = {"complete": False, "secret_hits": ledger["secret_hits"]}
        ref.stage(output, json.dumps(ledger, indent=2) + "\n")


def audit_arm(arm, run, configs, cases, profile):
    require(
        run["exit"] == 0
        and not run["log_secret_hits"]
        and run["tls"] in ("TLSv1.2", "TLSv1.3"),
        "process cleanup/TLS " + profile + arm,
    )
    acts = run["activations"]
    for n, cfg in enumerate(configs, 1):
        activation = acts[str(n)]
        require(
            activation["sha256"]
            == cfg["input_sha256" if arm == "C" else "generated_sha256"],
            "activation bytes",
        )
    if arm == "X":
        require(
            run["initial"]["generation"] == 1
            and run["idle"]["generation"] == len(configs),
            "initial and final generation",
        )
        require(
            not any(
                v
                for k, v in run["idle"].items()
                if k not in ("generation", "reload_failure_total")
            ),
            "idle resource recovery",
        )
    clients = run["clients"]
    require(
        set(clients) == set(cases) and all(r["case"] in cases for r in run["receipts"]),
        "case coverage",
    )
    results = {}
    for key, c in cases.items():
        label = f"{profile} {arm} {key}"
        r = clients[key]
        permitted = c["status"][arm]
        status = r["status"]
        sent = [x for x in run["receipts"] if x["case"] == key]
        require(
            (
                status in (401, "closed")
                if permitted == "closed_or_401"
                else status == permitted
            ),
            label + " status",
        )
        require(
            r["alpn"] == ("h2" if c["channel"] == "h2" else "http/1.1"), label + " ALPN"
        )
        require(
            acts[str(c["generation"])]["end"] <= r["start"] < r["end"],
            label + " ordering",
        )
        require(r["alias_probes"] == (3 if arm == "X" else 0), label + " alias fixture")
        dispatch = status == 200 and not c["other_host"]
        require(len(sent) == int(dispatch), label + " origin count")
        if dispatch:
            (x,) = sent
            require(
                x["public"] == c["public"]
                and x["path_ok"]
                and x["method_ok"]
                and x["body_ok"],
                label + " origin shape",
            )
            require(
                x["identity"] == ([] if c["account"] is None else [c["account"]])
                and not x["credential"]
                and not x["alias_fields"],
                label + " identity",
            )
            require(
                c["public"] or x["generation"] == min(c["generation"], 2),
                label + " generation",
            )
            require(
                r["start"] <= x["at"] <= x["answer"] <= r["end"],
                label + " receipt order",
            )
        if status != "closed":
            require(
                r["challenge"] == ("exact" if status == 401 else "none")
                and not r["response_secret_hits"]
                and not r["id_fields"],
                label + " response",
            )
            expected = (
                "empty" if not dispatch else ("sse" if c["channel"] == "sse" else "ok")
            )
            require(r["body"] == expected, label + " body")
        results[key] = {
            "status": status,
            "receipts": len(sent),
            "id": sent[0]["identity"] if sent else [],
        }
    if profile == "team":
        for mode in ("h1", "h2"):
            require(
                len({c["local_port"] for c in clients.values() if c["channel"] == mode})
                == 1,
                "same TLS " + mode,
            )
        pair = [x for x in run["receipts"] if x["case"] in ("h2-1", "h2-2")]
        require(
            max(x["at"] for x in pair) <= min(x["answer"] for x in pair), "parallel h2"
        )
        require(
            [clients[k]["stream"] for k in ("h2-1", "h2-2", "reuse-h2-rotated")]
            == [1, 3, 5],
            "h2 stream ids",
        )
        sse = clients["sse-v1-after-v2"]
        require(
            sse["first"]
            < acts["2"]["start"]
            < acts["2"]["end"]
            < sse["end"]
            < acts["3"]["start"],
            "retired SSE",
        )
        for k in ("2", "3"):
            require(
                acts[k]["rejected"] == (k == "3")
                and not acts[k]["command_secret_hits"],
                "v" + k + " activation outcome",
            )
            if arm == "X":
                status = acts[k]["status"]
                require(
                    status["generation"] == 2
                    and status["reload_failure_total"] == int(k == "3"),
                    "new generation",
                )
    return results


def audit(output):
    seal = output.with_suffix(".plan.json")
    raw = json.loads(output.read_bytes())
    expected = json.loads(seal.read_bytes())
    files = {k: Path(v) for k, v in expected["executables"].items()}
    require(
        set(files) == {"C", "X", "cli"}
        and expected["sha256"]["C"] == ref.PIN
        and raw["plan_sha256"] == sha(seal),
        "pin",
    )
    require(
        not raw["secret_hits"] and raw["complete"] and 0 < raw["elapsed_s"] < CAP,
        "incomplete or unsafe run",
    )
    require(
        expected == plan(files, expected["sha256"])
        and set(raw["runs"]) == set(PROFILES),
        "plan and profiles",
    )
    matrix = {}
    for name, p in PROFILES.items():
        cases = {k: c for k, c in expected["cases"].items() if c["profile"] == name}
        data = raw["runs"][name]
        configs = data["configs"]
        require(len(configs) == len(p["generations"]), "generation count")
        for cfg, group in zip(configs, p["generations"], strict=True):
            require(
                cfg["checked_sha256"] == cfg["generated_sha256"] == cfg["repeat_sha256"]
                and cfg["hashes_equal"]
                and not cfg["secret_hits"]
                and cfg["mode"] == "0600",
                "generated configuration",
            )
            require(
                cfg["summary"]
                == {
                    "algorithm": p["algorithm"],
                    "account_count": len(group),
                    "algorithm_source": "caddy_default"
                    if name == "default"
                    else "explicit",
                    "realm_source": "caddy_default"
                    if p["realm"] == "restricted"
                    else "explicit",
                    "authorization_removed": True,
                    "user_header": p["identity"],
                },
                "CLI metadata",
            )
            for slot in group:
                info = data["credentials"][slot]
                variant = (
                    {"2": "2b", "3": "2y"}.get(slot, "2a")
                    if name == "variants"
                    else "2a"
                )
                require(
                    info["ordinal"] == int(slot[0])
                    and info["variant"]
                    == (variant if p["algorithm"] == "bcrypt" else "argon2id"),
                    "hash variant",
                )
        if name in ("default", "team"):
            require(data["credentials"]["1"]["bytes"] == 72, "bcrypt length")
        if name == "variants":
            require(data["credentials"]["1"]["cost"] == 14, "bcrypt cost")
        for arm in "CX":
            for k, r in audit_arm(arm, data[arm], configs, cases, name).items():
                matrix.setdefault(k, {})[arm] = r
    require(set(matrix) == set(expected["cases"]), "all cases")
    totals = {}
    for arm in "CX":
        rows = [row[arm] for row in matrix.values()]
        totals[arm] = {
            "status": {
                str(v): sum(r["status"] == v for r in rows)
                for v in [200, 401, 404, "closed"]
            },
            "receipts": sum(r["receipts"] for r in rows),
            "verified_ids": sum(len(r["id"]) for r in rows),
        }
    diffs = [k for k, row in matrix.items() if row["C"] != row["X"]]
    return {
        "cases": matrix,
        "totals": totals,
        "planned": len(matrix),
        "different": diffs,
        "secret_hits": 0,
        "denied_dispatch": 0,
        "credential_dispatch": 0,
        "wrong_id": 0,
        "alias_forwarded": 0,
        "duplicate_post": 0,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--audit", type=Path)
    mode.add_argument("--output", type=Path)
    parser.add_argument("--caddy", type=Path, default=CADDY)
    parser.add_argument("--kubio", type=Path)
    parser.add_argument("--cli", type=Path)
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
            ref.stage(seal, json.dumps(expected, indent=2) + "\n")
            return
        require(json.loads(seal.read_bytes()) == expected, "run --dry-run first")
        execute(files, args.output, seal)
    print(json.dumps(audit(args.audit or args.output), sort_keys=True))


if __name__ == "__main__":
    main()
