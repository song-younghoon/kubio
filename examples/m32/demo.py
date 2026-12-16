"""M32 native manual certificate exercise. Only loopback, no system trust changes."""

import argparse
import asyncio
import base64
import concurrent.futures
import contextlib
import hashlib
import http.client
import http.server
import json
import os
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import manual_audit as audit
import orders
from aioquic.asyncio import QuicConnectionProtocol, connect
from aioquic.h3.connection import H3Connection
from aioquic.h3.events import DataReceived, HeadersReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import HandshakeCompleted
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization as pem
from cryptography.hazmat.primitives.asymmetric import ec
from orders import IP

FILES = Path(__file__).parent
HOSTS = ["manual.test", "second.test", "localhost", "plain.test"]
PATHS = ["one", "two"]


def ensure(ok, stage):
    if not ok:
        raise ValueError(stage)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def port():
    with socket.socket() as tcp, socket.socket(type=socket.SOCK_DGRAM) as udp:
        tcp.bind((IP, 0))
        udp.bind(tcp.getsockname())
        return tcp.getsockname()[1]


def candidates(root):
    # A separate synthetic issuer for the two manual hosts, never Kubio's own CA.
    now = datetime.now(UTC)
    key = ec.generate_private_key(ec.SECP256R1())

    def issue(host, purpose="normal", ca=False):
        subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, host)])
        private = key if ca else ec.generate_private_key(ec.SECP256R1())
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject if ca else issuer.subject)
            .public_key(private.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=2))
            .not_valid_after(now + timedelta(days=-1 if purpose == "expired" else 1))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(private.public_key()), False
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()),
                False,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=not ca,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=ca,
                    crl_sign=ca,
                    encipher_only=None,
                    decipher_only=None,
                ),
                True,
            )
        )
        if not ca:
            usage = x509.ExtendedKeyUsageOID
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.DNSName(host)]), False
            ).add_extension(
                x509.ExtendedKeyUsage(
                    [usage.CLIENT_AUTH if purpose == "client" else usage.SERVER_AUTH]
                ),
                False,
            )
        crt = builder.sign(key, hashes.SHA256())
        if ca:
            return crt
        return (
            crt.public_bytes(pem.Encoding.PEM),
            private.private_bytes(
                pem.Encoding.PEM, pem.PrivateFormat.PKCS8, pem.NoEncryption()
            ),
        )

    issuer = issue("Fixture", ca=True)
    (root / "issuer.pem").write_bytes(issuer.public_bytes(pem.Encoding.PEM))
    pairs = [[issue(host) for host in HOSTS[:2]] for _ in range(2)]
    broken = {
        "mismatch": (pairs[1][1][0], pairs[0][1][1]),
        "san": pairs[1][0],
        "expired": issue(HOSTS[1], "expired"),
        "purpose": issue(HOSTS[1], "client"),
        "missing": (None, pairs[1][1][1]),
        "chain": (pairs[1][1][0] + pairs[0][0][0], pairs[1][1][1]),
    }
    return pairs, broken


def install(root, pair, prefix=""):
    for name, material in zip(PATHS, pair, strict=True):
        for ext, value in zip(["pem", "key"], material, strict=True):
            f = root / f"{prefix}{name}.{ext}"
            if value is None:
                f.unlink(missing_ok=True)
            else:
                tmp = f.with_suffix(".staged")
                tmp.write_bytes(value)
                tmp.replace(f)


def secured(port, host, issuer):
    ctx = ssl.create_default_context(cafile=str(issuer))
    ctx.set_alpn_protocols(["http/1.1"])
    raw = socket.create_connection((IP, port), timeout=3)
    try:
        conn = ctx.wrap_socket(raw, server_hostname=host)
    except BaseException:
        raw.close()
        raise
    ensure(
        conn.selected_alpn_protocol() == "http/1.1" and not conn.session_reused,
        "full TLS",
    )
    return conn


def request(tls, host, path="/", headers=None, body=b""):
    fields = {"Host": host, "Content-Length": str(len(body)), **(headers or {})}
    head = [f"{'POST' if body else 'GET'} {path} HTTP/1.1"]
    head.extend(f"{k}: {v}" for k, v in fields.items())
    tls.sendall(("\r\n".join(head) + "\r\n\r\n").encode() + body)
    with http.client.HTTPResponse(tls) as reply:
        reply.begin()
        data = reply.read()
        ensure(
            data in (b"A", b"B", b"", b"second", b"local")
            or reply.status in (403, 421),
            "response",
        )
        return reply.status, data.decode() if data in (
            b"A",
            b"B",
            b"second",
            b"local",
        ) else None


class Quic(QuicConnectionProtocol):
    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.h3 = H3Connection(self._quic)
        self.done = asyncio.Event()
        self.record = {}
        self.body = bytearray()

    def quic_event_received(self, event):
        if isinstance(event, HandshakeCompleted):
            self.record.update(
                alpn=event.alpn_protocol,
                resumed=event.session_resumed,
                fingerprint=event.peer_certificates[0]
                .fingerprint(hashes.SHA256())
                .hex(),
            )
        for item in self.h3.handle_event(event):
            if isinstance(item, HeadersReceived):
                self.record["status"] = int(dict(item.headers)[b":status"])
            if isinstance(item, DataReceived):
                self.body.extend(item.data)
            if isinstance(item, (HeadersReceived, DataReceived)) and item.stream_ended:
                self.done.set()


async def quic(port, issuer):
    cfg = QuicConfiguration(
        is_client=True,
        alpn_protocols=["h3"],
        server_name=HOSTS[1],
        cafile=str(issuer),
        verify_mode=ssl.CERT_REQUIRED,
    )
    async with (
        asyncio.timeout(4),
        connect(IP, port, configuration=cfg, create_protocol=Quic) as peer,
    ):
        peer.h3.send_headers(
            0,
            [
                (b":method", b"GET"),
                (b":scheme", b"https"),
                (b":authority", HOSTS[1].encode()),
                (b":path", b"/"),
            ],
            end_stream=True,
        )
        peer.transmit()
        await peer.done.wait()
        return peer.record | {"body": peer.body == b"second"}


GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def accept_key(key):
    return base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()


class Echo(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.close_connection = True
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header(
            "Sec-WebSocket-Accept", accept_key(self.headers["Sec-WebSocket-Key"])
        )
        self.end_headers()
        while frame := self.rfile.read(2):
            n = frame[1] - 128
            ensure(0 <= n <= 125, "masked control")
            mask = self.rfile.read(4)
            message = bytes(b ^ mask[i % 4] for i, b in enumerate(self.rfile.read(n)))
            self.wfile.write(bytes([frame[0], n]) + message)
            if frame[0] == 0x88:
                break


@contextlib.contextmanager
def websocket(port, issuer):
    key = base64.b64encode(os.urandom(16)).decode()
    with secured(port, HOSTS[1], issuer) as conn, conn.makefile("rb") as wire:
        conn.sendall(
            (
                f"GET /socket HTTP/1.1\r\nHost: {HOSTS[1]}\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        ensure(
            wire.readline().startswith(b"HTTP/1.1 101 ")
            and http.client.parse_headers(wire)["Sec-WebSocket-Accept"]
            == accept_key(key),
            "upgrade",
        )

        def send(payload, opcode=0x82):
            mask = os.urandom(4)
            conn.sendall(
                bytes([opcode, 128 + len(payload)])
                + mask
                + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            )
            return (
                wire.read(2 + len(payload)) == bytes([opcode, len(payload)]) + payload
            )

        yield send


@contextlib.contextmanager
def sockets():
    with http.server.ThreadingHTTPServer((IP, 0), Echo) as echo:
        worker = threading.Thread(target=echo.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        try:
            yield echo.server_port
        finally:
            echo.shutdown()
            worker.join(timeout=1)


class Lab:
    def __init__(self, root, exe, peers, ws):
        self.root, self.exe, self.peers, self.ws = root, exe, peers, ws
        self.cfg = root / "manual.toml"
        self.issuer = root / "issuer.pem"
        self.ca = root / ".kubio/tls/root.pem"
        self.http, self.https = port(), port()
        while self.http == self.https:
            self.https = port()
        self.data = {
            "inputs": [],
            "events": {},
            "clients": [],
            "commands": {},
            "samples": {},
            "secret_hits": 0,
        }
        self.now = peers.now

    def write(self, swap=False, prefix=""):
        template = (FILES / "manual.toml.in").read_text()
        fields = {
            "HTTP": self.http,
            "HTTPS": self.https,
            "SOCKET": self.ws,
            "AUTH": self.peers.ports["auth"],
            "FIRST": self.peers.ports["B" if swap else "A"],
            "SECOND": self.peers.ports["A" if swap else "B"],
        }
        for name, number in fields.items():
            template = template.replace("@" + name + "@", str(number))
        for label in PATHS:
            template = template.replace('"' + label + ".", '"' + prefix + label + ".")
        self.cfg.write_text(template)
        self.data["inputs"].append(
            {"us": self.now(), "hash": sha(self.cfg.read_bytes()), "swapped": swap}
        )

    def inspect(self, blob):
        n = self.peers.secret_hits(blob) + int(b"PRIVATE KEY-----" in blob)
        self.data["secret_hits"] += n
        ensure(not n, "sensitive output")

    def cli(self, cmd, success=True):
        p = subprocess.run(
            [self.exe, *cmd.split(), "-c", self.cfg],
            check=False,
            capture_output=True,
            timeout=6,
        )
        self.inspect(p.stdout + p.stderr)
        ensure((p.returncode == 0) == success, "command " + cmd)
        return p

    def state(self):
        return json.loads(self.cli("status").stdout)

    def change(self, label, valid=True):
        start = self.now()
        p = self.cli("cert reload", valid)
        entry = {"start": start, "end": self.now(), "ok": not p.returncode}
        if valid:
            v = json.loads(p.stdout)
            entry.update(generation=v["generation"], changed=v["changed"])
        else:
            entry["identified"] = (
                b"site[1]" in p.stderr and audit.REASONS[label].encode() in p.stderr
            )
        self.data["commands"][label] = entry
        return entry

    @contextlib.contextmanager
    def running(self):
        proc = subprocess.Popen(
            [self.exe, "run", "-c", self.cfg],
            cwd=self.root,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        self.proc = proc
        try:
            until = time.monotonic() + 4
            while time.monotonic() < until:
                ensure(proc.poll() is None, "start")
                try:
                    with socket.create_connection((IP, self.http), timeout=0.5):
                        break
                except OSError:
                    time.sleep(0.015)
            else:
                raise TimeoutError("started")
            yield
            self.cli("stop")
            ensure(proc.wait(timeout=5) == 0, "stop")
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                raw, _ = proc.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise
            self.inspect(raw)

    def snapshot(self, label, with_quic=False):
        start = self.now()
        s = self.state()
        now = self.now()
        certs = sorted(s["certificates"], key=lambda x: HOSTS.index(x["host"]))
        record = {
            "generation": s["generation"],
            "start": start,
            "us": now,
            "utc": int(time.time()),
            "minimum": s["certificate_expires_seconds"],
            "sites": [],
            "fingerprints": [],
        }
        for host, c in zip(HOSTS, certs, strict=True):
            view = {k: c[k] for k in audit.FIELDS}
            record["sites"].append(view)
            if host == HOSTS[3]:
                continue
            with secured(
                self.https, host, self.ca if host == HOSTS[2] else self.issuer
            ) as sock:
                record["fingerprints"].append(
                    {
                        "site": view["site"],
                        "sha256": sha(sock.getpeercert(True)),
                        "resumed": sock.session_reused,
                    }
                )
        if with_quic:
            record["h3"] = asyncio.run(quic(self.https, self.issuer))
        (pool,) = [p for p in s["passive_policies"] if p]
        first = pool["targets"][0]
        record["first"] = {
            k: first[k]
            for k in (
                "failures",
                "active_up",
                "excluded",
                "remaining_ms",
                "contributions",
            )
        }
        record["next"] = pool["targets"][1]["failures"]
        self.data["events"][label] = record

    def order(self, tls, i, code=200, deny=False):
        headers, body = self.peers.issue(i, status=code, deny=deny)
        start = self.now()
        status, target = request(tls, HOSTS[0], orders.PATH, headers, body)
        self.data["clients"].append(
            {
                "id": i,
                "us": start,
                "end": self.now(),
                "status": status,
                "origin": target,
                "sha256": sha(tls.getpeercert(True)),
            }
        )

    def idle(self, label):
        until = time.monotonic() + 3
        while True:
            s = self.state()
            fields = {
                k: s[k]
                for k in [
                    "active_requests",
                    "upstream_in_use",
                    "upstream_waiting",
                    "active_probes",
                    "auth_jobs_active",
                    "retired_generations",
                ]
            }
            if not any(fields.values()):
                break
            ensure(time.monotonic() < until, "idle " + label)
            time.sleep(0.02)
        self.data["samples"][label] = fields | {
            "fd": len(os.listdir(f"/proc/{self.proc.pid}/fd")),
            "tasks": s["runtime_tasks"],
        }

    def local_checks(self):
        c = http.client.HTTPConnection(IP, self.http, timeout=2)
        try:
            c.request("GET", "/a%20b?x=1&x=2", headers={"Host": HOSTS[2]})
            r = c.getresponse()
            self.data["redirect"] = [
                r.status,
                r.getheader("Location")
                == f"https://localhost:{self.https}/a%20b?x=1&x=2",
            ]
            r.read()
        finally:
            c.close()
        for name in ("unknown.test", HOSTS[3]):
            try:
                with secured(self.https, name, self.issuer):
                    raise ValueError("unexpected TLS")
            except ssl.SSLCertVerificationError:
                raise
            except (ssl.SSLError, ConnectionResetError):
                self.data[name] = True
        with secured(self.https, HOSTS[2], self.ca) as tls:
            self.data["mismatch"] = request(tls, HOSTS[1])[0]
        with secured(self.https, HOSTS[2], self.ca) as tls:
            self.data["local"] = list(request(tls, HOSTS[2]))
        self.data["private"] = (
            self.root / ".kubio/manual.toml.sock"
        ).stat().st_mode & 0o777

    def exercise(self):
        (self.root / "public").mkdir()
        (self.root / "public/sentinel").write_text("not a key")
        pairs, bad = candidates(self.root)
        self.data["published"] = [
            [sha(ssl.PEM_cert_to_DER_cert(crt.decode())) for crt, _ in pair]
            for pair in pairs
        ]
        install(self.root, pairs[0])
        self.write()
        with socket.socket() as taken:
            taken.bind((IP, self.http))
            taken.listen()
            self.cli("check")
            self.data["read_only"] = not (self.root / ".kubio").exists() and not any(
                self.peers.data.values()
            )
        with self.running():
            local_root = self.ca.read_bytes()
            self.local_checks()
            self.snapshot("initial", True)
            with (
                secured(self.https, HOSTS[0], self.issuer) as kept,
                websocket(self.https, self.issuer) as echo,
            ):
                self.order(kept, 1)
                self.order(kept, 2, 503)
                self.order(kept, 3, 503)
                self.order(kept, 4)
                self.snapshot("excluded")
                self.data["echo"] = [echo(b"before")]
                self.write(True)
                for name, broken in bad.items():
                    install(self.root, [pairs[1][0], broken])
                    self.change(name, False)
                    self.snapshot(name)
                install(self.root, pairs[1])
                key = self.root / "two.key"
                key.unlink()
                key.symlink_to("public/sentinel")
                self.change("static", False)
                self.snapshot("static")
                install(self.root, pairs[1])
                self.cli("check")
                self.change("new")
                self.snapshot("new", True)
                self.order(kept, 5)
                self.order(kept, 6, deny=True)
                with secured(self.https, HOSTS[0], self.issuer) as fresh:
                    self.order(fresh, 7)
                self.data["echo"] += [echo(b"after"), echo(b"\x03\xe8", 0x88)]
                self.change("again")
                self.snapshot("again")
            self.idle("before")
            for i in range(6):
                install(self.root, pairs[i % 2])
                self.change(f"repeat{i}")
            self.idle("after")
            self.snapshot("repeat")
            self.cli("reload")
            self.snapshot("swapped")
            with secured(self.https, HOSTS[0], self.issuer) as fresh:
                self.order(fresh, 8, 503)
                self.order(fresh, 9, 503)
                self.order(fresh, 10)
            self.snapshot("second_excluded")
            install(self.root, pairs[0])
            install(self.root, pairs[1], "next")
            self.write(False, "next")
            begin = threading.Barrier(2)

            def reload_all():
                begin.wait(timeout=3)
                return self.cli("reload").returncode

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as workers:
                result = workers.submit(reload_all)
                begin.wait(timeout=3)
                self.change("race")
                self.data["race_reload"] = result.result(timeout=8)
            self.snapshot("race", True)
            install(self.root, pairs[0], "next")
            self.change("rollback")
            self.snapshot("rollback")
            with secured(self.https, HOSTS[0], self.issuer) as fresh:
                self.order(fresh, 11)
            self.idle("rollback")
        install(self.root, [pairs[1][0], bad["mismatch"]], "next")
        self.data["invalid_restart"] = [
            self.cli(k, False).returncode for k in ("check", "run")
        ]
        install(self.root, pairs[0], "next")
        self.cli("check")
        with self.running():
            self.data["reused_root"] = self.ca.read_bytes() == local_root
            self.snapshot("restart")
            with secured(self.https, HOSTS[0], self.issuer) as fresh:
                self.order(fresh, 12)
            self.idle("restart")
        return self.data


def run(exe):
    old = os.umask(0o077)
    try:
        with (
            tempfile.TemporaryDirectory(prefix="manual.") as d,
            sockets() as ws,
            orders.Peers(HOSTS[0]) as peers,
        ):
            lab = Lab(Path(d), exe, peers, ws)
            raw = lab.exercise()
        raw["receipts"] = peers.data
        lab.inspect(json.dumps(raw).encode())
        return raw
    finally:
        os.umask(old)


def dump(path, data):
    with path.open("x") as target:
        json.dump(data, target, indent=2, sort_keys=True)
        target.write("\n")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--kubio", type=Path)
    p.add_argument("--output", type=Path)
    p.add_argument("--audit", type=Path)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    if a.audit:
        print(json.dumps(audit.audit(a.audit), sort_keys=True))
        return
    if not a.kubio:
        p.error("--kubio is required")
    exe = a.kubio.resolve(strict=True)
    plan = audit.plan(exe)
    if a.output:
        seal = a.output.with_suffix(".plan.json")
        ensure(not a.output.exists(), "fresh file")
        if a.dry_run:
            dump(seal, plan)
        else:
            ensure(json.loads(seal.read_text()) == plan, "run --dry-run first")
    if a.dry_run:
        print(json.dumps(plan, sort_keys=True))
        return
    start = time.monotonic()
    result = run(exe)
    result["elapsed_s"] = round(time.monotonic() - start, 4)
    result["sha256"] = plan["kubio_sha256"]
    if a.output:
        dump(a.output, result)
    audit.evaluate(result)
    print(
        "상태                         설정 세대   1번 리프 앞 16자리   2번 리프 앞 16자리   첫 원점 제외 잔여(ms)"
    )
    for name, title in [
        ("initial", "교체 전"),
        ("mismatch", "두 번째 키 불일치"),
        ("new", "두 인증서 교체"),
        ("again", "변경 없이 재호출"),
        ("swapped", "전체 설정 교체"),
        ("rollback", "이전 파일 복구"),
        ("restart", "재시작"),
    ]:
        row = result["events"][name]
        first, second = row["fingerprints"][:2]
        print(
            f"{title:20} {row['generation']:>3}       {first['sha256'][:16]}    {second['sha256'][:16]}   {row['first']['remaining_ms']:>8}"
        )
    print(
        "주문별 상태·원점",
        " ".join(f"{r['status']}/{r['origin'] or '-'}" for r in result["clients"]),
    )
    print("HTTP/1.1 유지 연결, WebSocket 및 새 HTTP/3 연결 검증 통과")


if __name__ == "__main__":
    main()
