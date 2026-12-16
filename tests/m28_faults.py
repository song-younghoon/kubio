"""M28 native HTTPS. --output FILE --dry-run seals expectations. --audit FILE is offline."""

import argparse
import http.client
import json
import os
import socket
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import h2.config
import h2.connection
import h2.events
import m22_streams as wire
import m27_reference as ref
import m28_fault_peers as fixtures
from m27_reference import HOST, IP, command, hits, process, request, require, sha
from m28_fault_peers import BIG, TRAILER, Peers, listen, unsafe

import tls

# No-auth means no HTTP receipt. A failed TLS handshake is checked separately.
STATUSES = {
    "refused": 502,
    "recovered": 200,
    "untrusted": 502,
    "interrupted": 502,
    "invalid-head": 502,
    "partial": 502,
    "limit-plus": 502,
    "limit": 200,
    "reuse": 200,
    "timeout": 504,
    "slow-body": 504,
    "cancel-before": "reset",
    "hold-first": 200,
    "hold-second": 200,
    "overload": 503,
    "large": 200,
    "ws": 101,
    "ws-cancel": 101,
    "grpc": 200,
    "grpc-cancel": 200,
    "restore": 200,
    "again": 200,
    "shutdown": "stop",
}
CASES = {
    k: {
        "id": n,
        "status": code,
        "method": "POST" if k.startswith("grpc") or k == "large" else "GET",
        "auth": int(k not in ("refused", "untrusted", "overload")),
        "business": int(code in (200, 101)),
    }
    for n, (k, code) in enumerate(STATUSES.items(), 1)
}
IDLE = [
    "active_requests",
    "connections",
    "upstream_in_use",
    "upstream_waiting",
    "active_probes",
    "retired_generations",
    "upstream_open_connections",
]
QUIET = ["start", "reload1", "reload2", "reload3"]
DEADLINE_MS = 900
FD_GROWTH = 1
CAP = 30


def plan(executable, digest):
    return {
        "schema": "m28-native-1",
        "exe": executable,
        "sha256": digest,
        "source": {
            p.name: sha(p)
            for p in [
                Path(__file__),
                *(Path(x.__file__) for x in (wire, ref, fixtures, tls)),
            ]
        },
        "cap_s": CAP,
        "estimate_s": {"setup": 3, "faults": 7, "streams": 4, "shutdown": 4},
        "cases": CASES,
        "deadline_ms": DEADLINE_MS,
        "permits": 2,
        "max_fd_growth": FD_GROWTH,
        "expectations": [
            "Native structured TLS site. One non-listening auth port then same URL listening. Untrusted TLS peer sees handshake failure.",
            "Match private cookie and authorization and synthetic URI on auth GET. Reject identity input. No business credentials or unverified identity. No replays.",
            "No complete auth reply, no dispatch. Hang before or after headers. Hold two auth GETs, reject third without dispatch. Reuse after a 64 KiB reply.",
            "HTTP/2 reset before approval closes pending auth. Large POST reaches origin before client sends remainder. WebSocket and gRPC echo then cancellation reaches origin. Verify safe trailers both directions.",
            "Reject invalid check/reload. Reload three times and verify idle permits, sockets, generation and FD. Graceful stop while auth pending, no business dispatch. Partial start releases occupied listener candidate.",
        ],
        "idle": IDLE,
    }


def config(peers, http, https, verify, plain, secure, rpc):
    def route(prefix, target, url):
        return f"""
[[site.route]]
{prefix}
proxy="{target}"
[site.route.forward_auth]
url="{url}/verify"
strip_credentials=true
copy_headers={{ Remote-User="X-Authenticated-User", Remote-Groups="X-Authenticated-Groups" }}
timeout_ms={DEADLINE_MS}
max_in_flight=2
"""

    web = f"http://{IP}:{plain}"
    auth = f"http://{IP}:{verify}"
    return (
        f"""[server]
http_listen="{IP}:{http}"
https_listen="{IP}:{https}"
access_log=true
[server.limits]
grace_s=2
[[site]]
host="{HOST}"
tls={{cert="leaf.pem",key="leaf.key"}}
"""
        + route(f'path="{peers.path("untrusted")}"', web, f"https://{IP}:{secure}")
        + route('path_prefix="/rpc"', f"h2c://{IP}:{rpc}", auth)
        + route("", web, auth)
    )


def invalids(cfg):
    return {
        "no-strip": cfg.replace("strip_credentials=true", "strip_credentials=false"),
        "strip-field": cfg.replace("strip_credentials=true", ""),
        "extra": cfg.replace(
            "strip_credentials=true", "strip_credentials=true\ncopy_all=true"
        ),
        "alias": cfg.replace("Remote-User=", "Remote_User="),
        "credential": cfg.replace("Remote-User=", "Authorization="),
        "destination": cfg.replace("X-Authenticated-User", "Connection"),
        "many-to-one": cfg.replace("X-Authenticated-Groups", "X-Authenticated-User"),
        "case": cfg.replace("Remote-User=", 'remote-user="Remote-User", Remote-User='),
        "rewrite-id": cfg.replace(
            "[site.route.forward_auth]",
            'request_headers={Remote-Groups="marker"}\n[site.route.forward_auth]',
        ),
        "restore-cookie": cfg.replace(
            "[site.route.forward_auth]",
            'request_headers={Cookie="marker"}\n[site.route.forward_auth]',
        ),
        "query": cfg.replace('/verify"', '/verify?value=1"'),
        "permit-low": cfg.replace("max_in_flight=2", "max_in_flight=0"),
        "permit-high": cfg.replace("max_in_flight=2", "max_in_flight=129"),
        "clock-low": cfg.replace(f"timeout_ms={DEADLINE_MS}", "timeout_ms=0"),
        "clock-high": cfg.replace(f"timeout_ms={DEADLINE_MS}", "timeout_ms=60001"),
    }


class Trial:
    def __init__(self, root, row, exe):
        self.root = root
        self.row = row
        self.exe = exe
        self.peers = Peers(row, CASES)
        self.cfg = root / "test.toml"
        self.control = root / ".kubio/test.toml.sock"
        self.row.update(clients=[], samples={}, invalid={})

    def cli(self, verb, ok=True):
        res = command(self.root, self.exe, verb, "-c", self.cfg, ok=ok)
        require(not hits(res.stdout + res.stderr, self.peers.private), "CLI privacy")
        return res.returncode

    def sample(self, name, gen, idle=False, leases=None):
        def check():
            if not self.control.is_socket():
                return False
            with socket.socket(socket.AF_UNIX) as s:
                s.settimeout(1)
                s.connect(str(self.control))
                s.sendall(b"status\n")
                with s.makefile("rb") as f:
                    if f.readline() != b"OK\n":
                        return False
                    data = f.read()
            require(not hits(data, self.peers.private), "status privacy")
            d = json.loads(data)
            if d.get("generation") != gen or not d.get("ready"):
                return False
            if idle and any(d[k] for k in IDLE):
                return False
            if leases is not None and d["upstream_in_use"] != leases:
                return False
            fields = IDLE + [
                "generation",
                "target_count",
                "upstream_opened_total",
                "upstream_closed_total",
                "upstream_reused_total",
                "cancelled_total",
            ]
            self.row["samples"][name] = {k: d[k] for k in fields} | {
                "fd": len(os.listdir(f"/proc/{self.child.pid}/fd")),
                "us": self.peers.stamp(),
            }
            return True

        try:
            tls.wait_for(check, 3)
        except AssertionError:
            raise ValueError("status " + name) from None

    def client(self, key):
        r = {"id": CASES[key]["id"], "at_us": self.peers.stamp()}
        self.row["clients"].append(r)
        return r

    def connect(self, protocol="http/1.1"):
        return tls.tls(self.https, HOST, self.root / "ca.pem", protocol)

    def done(self, key, client, status):
        client.update(status=status, end_us=self.peers.stamp())
        require(status == CASES[key]["status"], key + " status")

    def get(self, key):
        p = self.peers
        c = self.client(key)
        with self.connect() as s, request(s, p.path(key), p.client_fields(key)) as r:
            body = r.read()
            c["private"] = hits(repr(r.getheaders()).encode() + body, p.private)
            require(not c["private"] and (r.status != 200 or body == b"OK"), "response")
            self.done(key, c, r.status)

    def send(self, s, key, extra, method="GET"):
        fields = "".join(f"{k}: {v}\r\n" for k, v in self.peers.client_fields(key))
        s.sendall(
            f"{method} {self.peers.path(key)} HTTP/1.1\r\nHost: {HOST}\r\n{fields}{extra}\r\n".encode()
        )

    def large(self):
        key = "large"
        c = self.client(key)
        with self.connect() as s:
            self.send(s, key, f"Content-Length: {len(BIG)}\r\n", "POST")
            s.sendall(BIG[:8192])
            require(self.peers.prefix.wait(2), "origin did not stream")
            c["tail_us"] = self.peers.stamp()
            s.sendall(BIG[8192:])
            with http.client.HTTPResponse(s) as r:
                r.begin()
                require(
                    r.read() == b"OK" and not unsafe(r.getheaders()), "large response"
                )
                self.done(key, c, r.status)

    def ws(self, key):
        c = self.client(key)
        with self.connect() as s:
            self.send(s, key, wire.UPGRADE)
            with http.client.HTTPResponse(s) as r:
                r.begin()
                c["private"] = unsafe(r.getheaders())
                require(
                    r.status == 101
                    and r.getheader("Sec-WebSocket-Accept") == wire.ACCEPT,
                    "upgrade",
                )
            with s.makefile("rb") as f:
                for _ in range(2):
                    s.sendall(wire.frame(b"ping"))
                    require(f.read(6) == b"\x81\x04pong", "ws data")
                if key == "ws":
                    s.sendall(wire.frame(b"\x03\xe8", 0x88))
                    require(f.read(4) == b"\x88\x02\x03\xe8", "ws close")
                else:
                    s.shutdown(socket.SHUT_RDWR)
                    self.wait_close(key)
            self.done(key, c, 101)

    def wait_close(self, key):
        require(self.peers.closed[key].wait(2), key + " cancellation")

    def h2(self, key):
        p = self.peers
        c = self.client(key)
        with self.connect("h2") as sock:
            conn = h2.connection.H2Connection(
                h2.config.H2Configuration(header_encoding="ascii")
            )
            conn.initiate_connection()
            conn.send_headers(
                1,
                [
                    (":authority", HOST),
                    (":path", p.path(key)),
                    (":scheme", "https"),
                    (":method", CASES[key]["method"]),
                    ("te", "trailers"),
                    ("content-type", "application/grpc"),
                    *p.client_fields(key),
                ],
                end_stream=key == "cancel-before",
            )
            sock.sendall(conn.data_to_send())
            data = bytearray()
            result = {"private": 0}

            def receive(until):
                while not until():
                    buf = sock.recv(65536)
                    require(buf, "early h2 close")
                    for e in conn.receive_data(buf):
                        if isinstance(e, h2.events.ResponseReceived):
                            result["status"] = int(dict(e.headers)[":status"])
                            result["private"] += unsafe(e.headers)
                        elif isinstance(e, h2.events.DataReceived):
                            data.extend(e.data)
                        elif isinstance(e, h2.events.TrailersReceived):
                            result["private"] += unsafe(e.headers)
                            result["trailers_ok"] = (
                                TRAILER in e.headers
                                and dict(e.headers).get("grpc-status") == "0"
                            )
                        elif isinstance(e, h2.events.StreamEnded):
                            result["ended"] = True
                        elif isinstance(e, h2.events.StreamReset):
                            require(False, "unexpected RPC reset")
                    sock.sendall(conn.data_to_send())

            if key == "cancel-before":
                require(p.started[key].wait(2), "auth pending")
                self.sample("pending", 1, leases=1)
            else:
                for i in range(1, 3):
                    conn.send_data(1, wire.rpc_blob(b"ping"))
                    sock.sendall(conn.data_to_send())
                    expected = wire.rpc_blob(b"pong") * i
                    receive(lambda frame=expected: len(data) >= len(frame))
                    require(data == expected, "gRPC echo")
                c.update(result)
            if key == "grpc":
                conn.send_headers(1, [TRAILER, *p.bad_trailers()], end_stream=True)
                sock.sendall(conn.data_to_send())
                receive(lambda: result.get("ended"))
                c.update(result)
            else:
                c["cancel_us"] = p.stamp()
                conn.reset_stream(1, error_code=8)
                sock.sendall(conn.data_to_send())
                self.wait_close(key)
            self.done(key, c, result.get("status", "reset"))

    def run(self):
        tls.openssl(self.root)
        p = self.peers
        with (
            p.auth() as auth,
            p.origin() as business,
            p.rpc() as rpc,
            p.untrusted(self.root) as bad,
        ):
            for server in (business, rpc, bad):
                server.server_bind()
            http, self.https = tls.ports(2)
            cfg = config(
                p,
                http,
                self.https,
                auth.server_port,
                business.server_port,
                bad.server_address[1],
                rpc.server_address[1],
            )
            self.cfg.write_text(cfg)
            self.row["config"] = sha(self.cfg)
            self.cli("check")
            with socket.socket() as busy:
                busy.bind((IP, self.https))
                busy.listen()
                self.row["partial_start"] = self.cli("run", False)
                with socket.socket() as probe:
                    probe.bind((IP, http))
                    self.row["released_listener"] = True
            with (
                listen(business),
                listen(rpc),
                listen(bad),
                process(
                    self.root, [self.exe, "run", "-c", self.cfg], self.row, p.private
                ) as child,
            ):
                self.child = child
                self.sample("start", 1, True)
                for key, bad_config in invalids(cfg).items():
                    self.cfg.write_text(bad_config)
                    self.row["invalid"][key] = {
                        "sha256": sha(self.cfg),
                        "check": self.cli("check", False),
                        "reload": self.cli("reload", False),
                    }
                self.cfg.write_text(cfg)
                require(sha(self.cfg) == self.row["config"], "restore")
                self.sample("retained", 1, True)
                self.get("refused")
                with listen(auth):
                    self.faults()
            self.row.update(
                socket_removed=not self.control.exists(),
                secret_hits=hits(json.dumps(self.row).encode(), p.private),
            )

    def faults(self):
        p = self.peers
        for key in (
            "recovered",
            "untrusted",
            "interrupted",
            "invalid-head",
            "partial",
            "limit-plus",
            "limit",
            "reuse",
            "timeout",
            "slow-body",
        ):
            # Wait out the native passive cooldown (1 ms) without sending extra requests.
            if key != "reuse":
                time.sleep(0.01)
            self.get(key)
            if key in ("timeout", "slow-body"):
                self.wait_close(key)
        time.sleep(0.01)
        self.h2("cancel-before")
        self.sample("released", 1, leases=0)
        with ThreadPoolExecutor(max_workers=2) as pool:
            pair = [pool.submit(self.get, k) for k in ("hold-first", "hold-second")]
            try:
                require(
                    all(p.started[k].wait(2) for k in ("hold-first", "hold-second")),
                    "both pending",
                )
                self.sample("held", 1, leases=2)
                self.get("overload")
            finally:
                p.release.set()
            for f in pair:
                f.result()
        self.large()
        self.ws("ws")
        self.ws("ws-cancel")
        self.h2("grpc")
        self.h2("grpc-cancel")
        for n, name in enumerate(("restore", "again", "shutdown"), 1):
            self.cli("reload")
            self.sample("reload" + str(n), n + 1, True)
            if name != "shutdown":
                self.get(name)
        c = self.client("shutdown")
        with self.connect() as s:
            self.send(s, "shutdown", "")
            require(p.started["shutdown"].wait(2), "shutdown pending")
            self.sample("stopping", 4, leases=1)
            self.cli("stop")
            self.wait_close("shutdown")
            self.child.wait(timeout=4)
            self.done("shutdown", c, "stop")


def audit(path):
    seal = path.with_suffix(".plan.json")
    spec = json.loads(seal.read_bytes())
    row = json.loads(path.read_bytes())
    require(
        spec == plan(spec["exe"], spec["sha256"]) and row["seal"] == sha(seal), "plan"
    )
    require(
        row["exit"] == 0
        and row["socket_removed"]
        and row["partial_start"] != 0
        and row["released_listener"]
        and row["tls_refused"] == 1,
        "lifetime",
    )
    require(
        0 < row["elapsed_s"] < CAP
        and row["log_secret_hits"] == row["secret_hits"] == 0,
        "privacy and duration",
    )
    invalid = row["invalid"]
    require(
        invalid.keys() == invalids("").keys()
        and len({v["sha256"] for v in invalid.values()} | {row["config"]})
        == len(invalid) + 1
        and all(v["check"] and v["reload"] for v in invalid.values()),
        "invalid configs",
    )

    def by_id(source):
        items = row[source]
        expected = {
            k: case["id"]
            for k, case in CASES.items()
            if source == "clients" or case[source]
        }
        require(
            Counter(v["id"] for v in items) == Counter(expected.values()),
            source + " missing/duplicate",
        )
        by_number = {v["id"]: v for v in items}
        return {k: by_number[i] for k, i in expected.items()}

    clients, auth, origin = (by_id(s) for s in ("clients", "auth", "business"))
    for k, c in clients.items():
        require(
            c["status"] == CASES[k]["status"]
            and c["at_us"] < c["end_us"]
            and c.get("private", 0) == 0,
            "client " + k,
        )
        if k in auth:
            a = auth[k]
            require(
                c["at_us"] <= a["at_us"] <= c["end_us"]
                and a["empty"]
                and a["method"] == CASES[k]["method"]
                and a["credentials_ok"]
                and a["verify_ok"]
                and not a["forged_count"],
                "auth " + k,
            )
        if k in origin:
            o = origin[k]
            require(
                auth[k]["sent_us"] <= o["at_us"] <= c["end_us"]
                and o["linked"]
                and o["method"] == CASES[k]["method"]
                and o["identity_ok"]
                and o["credential_count"] == 0,
                "business " + k,
            )
    require(
        auth["limit"]["offered"] == 65536
        and auth["limit-plus"]["offered"] == 65537
        and auth["limit"]["port"] == auth["reuse"]["port"],
        "bounded drain/reuse",
    )
    deadlines = {}
    for k in ("timeout", "slow-body"):
        a = auth[k]
        deadlines[k] = (a["closed_us"] - a["at_us"]) / 1000
        require(
            DEADLINE_MS - 100 <= deadlines[k] <= DEADLINE_MS + 1000, "timeout window"
        )
    require(
        auth["cancel-before"]["at_us"]
        < clients["cancel-before"]["cancel_us"]
        <= auth["cancel-before"]["closed_us"]
        < auth["cancel-before"]["at_us"] + DEADLINE_MS * 1000,
        "early abort",
    )
    require(
        all(
            auth[k]["at_us"]
            <= clients["overload"]["at_us"]
            < clients["overload"]["end_us"]
            <= auth[k]["sent_us"]
            for k in ("hold-first", "hold-second")
        ),
        "admission ordering",
    )
    require(
        origin["large"]["body_ok"]
        and origin["large"]["prefix_us"] <= clients["large"]["tail_us"],
        "streaming POST",
    )
    require(
        all(
            origin[k]["frames"] == 2 for k in ("ws", "ws-cancel", "grpc", "grpc-cancel")
        ),
        "single authorization per stream",
    )
    require(
        origin["grpc"]["upload_marker"]
        and origin["grpc"]["upload_private"] == 0
        and clients["grpc"]["trailers_ok"]
        and clients["grpc"]["ended"]
        and origin["grpc-cancel"]["reset_us"] >= clients["grpc-cancel"]["cancel_us"]
        and origin["ws-cancel"]["closed_us"] <= clients["ws-cancel"]["end_us"],
        "trailers and cancellation",
    )
    s = row["samples"]
    fds = [s[k]["fd"] for k in QUIET]
    require(
        s["retained"]["generation"] == 1
        and all(
            s[k]["generation"] == gen
            and not any(s[k][field] for field in IDLE)
            and s[k]["upstream_opened_total"] == s[k]["upstream_closed_total"]
            and s[k]["target_count"] == 6
            for gen, k in enumerate(QUIET, 1)
        )
        and max(fds[1:]) <= fds[0] + FD_GROWTH,
        "reclaimed",
    )
    require(
        all(
            s[k]["upstream_in_use"] == n
            for k, n in {"released": 0, "pending": 1, "held": 2, "stopping": 1}.items()
        )
        and s["reload1"]["upstream_reused_total"] > 0
        and s["stopping"]["us"] < auth["shutdown"]["closed_us"],
        "permits and shutdown",
    )
    return {
        "requests": len(clients),
        "auth_get": len(auth),
        "business": len(origin),
        "status": dict(Counter(str(c["status"]) for c in clients.values())),
        "auth_disconnect_ms": deadlines,
        "fd": fds,
        "invalid_pairs": len(invalid),
        "credentials_or_identity_leaks": 0,
        "secret_hits": 0,
        "elapsed_s": row["elapsed_s"],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--audit", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    opts = parser.parse_args()
    if opts.audit:
        print(json.dumps(audit(opts.audit)))
        return
    exe = Path(os.environ["KUBIO"]).resolve()
    seal = opts.output.with_suffix(".plan.json")
    spec = plan(str(exe), sha(exe))
    require(not opts.output.exists(), "new path required")
    if opts.dry_run:
        with seal.open("x") as f:
            json.dump(spec, f, indent=2)
        return
    require(json.loads(seal.read_bytes()) == spec, "dry-run required")
    row = {"seal": sha(seal)}
    start = time.monotonic()
    os.umask(0o077)
    try:
        with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
            Trial(Path(tmp), row, exe).run()
    finally:
        row["elapsed_s"] = round(time.monotonic() - start, 4)
        with opts.output.open("x") as f:
            json.dump(row, f, indent=2)
    print(json.dumps(audit(opts.output)))


if __name__ == "__main__":
    main()
