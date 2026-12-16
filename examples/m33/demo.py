"""Native local TLS alarm exercise with disposable certificates and isolated control sockets."""

import argparse
import contextlib
import hashlib
import http.client
import json
import os
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import manual_audit as audit
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization as pem
from cryptography.hazmat.primitives.asymmetric import ec
from manual_audit import HOST, check

IP = "127.0.0.1"
CONFIG = Path(__file__).with_name("manual.toml.in")


def utc_ms():
    return time.time_ns() // 1_000_000


def sha(value):
    return hashlib.sha256(value).hexdigest()


def issue(host, until, issuer=None, signer=None):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, host)])
    ca = issuer is None
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject if ca else issuer.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.fromtimestamp(int(time.time()) - 120, UTC))
        .not_valid_after(datetime.fromtimestamp(until, UTC))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(
                (signer or key).public_key()
            ),
            False,
        )
        .add_extension(
            x509.KeyUsage(not ca, False, False, False, False, ca, ca, None, None), True
        )
    )
    if not ca:
        cert = cert.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(host)]), False
        ).add_extension(
            x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]), False
        )
    return cert.sign(signer or key, hashes.SHA256()), key


@contextlib.contextmanager
def filled_pipe():
    # Linux. No reader until after the checks. Backpressure starts before the first event.
    reader, writer = os.pipe()
    try:
        os.set_blocking(writer, False)
        with contextlib.suppress(BlockingIOError):
            while True:
                os.write(writer, b" " * 4096)
        os.set_blocking(writer, True)
        yield reader, writer
    finally:
        os.close(writer)
        os.close(reader)


class Trial:
    def __init__(self, folder, exe):
        self.start = time.monotonic_ns()
        self.exe = exe
        self.folder = folder
        self.cfg = folder / "lab.toml"
        self.sock = folder / ".kubio/lab.toml.sock"
        with socket.socket() as one, socket.socket() as two:
            for s in [one, two]:
                s.bind((IP, 0))
            self.https = two.getsockname()[1]
            self.template = (
                CONFIG.read_text()
                .replace("@HTTP@", str(one.getsockname()[1]))
                .replace("@HTTPS@", str(self.https))
            )
        self.ca, self.signer = issue("Fixture", int(time.time()) + 86400)
        self.root = self.ca.public_bytes(pem.Encoding.PEM)
        self.keys = {}
        self.condition = threading.Condition()
        self.data = {
            "logs": [],
            "config": {},
            "changes": {},
            "views": {},
            "peers": {},
            "leaves": {},
            "calls": [],
            "stopped": [],
        }

    def now(self):
        return (time.monotonic_ns() - self.start) // 1000

    def leaf(self, name, seconds):
        cert, key = issue(
            HOST[name[0]], int(time.time()) + seconds, self.ca, self.signer
        )
        self.keys[name] = (
            cert.public_bytes(pem.Encoding.PEM),
            key.private_bytes(
                pem.Encoding.PEM, pem.PrivateFormat.PKCS8, pem.NoEncryption()
            ),
        )
        self.data["leaves"][name] = {
            "fp": sha(cert.public_bytes(pem.Encoding.DER)),
            "end": int(cert.not_valid_after_utc.timestamp()),
            "start": int(cert.not_valid_before_utc.timestamp()),
        }

    def install(self, name, wrong=False, chain=False):
        cert, key = self.keys[name]
        if wrong:
            key = self.keys["A1"][1]
        for ext, content in [
            ("pem", cert + self.root if chain else cert),
            ("key", key),
        ]:
            temp = self.folder / "staged"
            temp.write_bytes(content)
            temp.replace(self.folder / f"{name[0]}.{ext}")

    def configure(self, label, order="ABp", warning=6, critical=3, buffer=128):
        head, alpha, beta, plain = self.template.split("[[site]]")
        sections = {
            "A": alpha,
            "B": beta,
            "p": plain,
            "C": alpha.replace("alpha.test", HOST["C"]).replace('"A.', '"C.'),
            "c": plain.replace("plain.test", HOST["C"]),
        }
        cfg = head.replace(
            "warning_seconds = 6", f"warning_seconds = {warning}"
        ).replace("critical_seconds = 3", f"critical_seconds = {critical}").replace(
            "log_buffer = 128", f"log_buffer = {buffer}"
        ) + "".join("[[site]]" + sections[k] for k in order)
        self.cfg.write_text(cfg)
        self.data["config"][label] = {
            "sha256": sha(cfg.encode()),
            "order": order,
            "warning": warning,
            "critical": critical,
            "buffer": buffer,
        }

    def call(self, cmd, *flags):
        start = self.now()
        proc = subprocess.run(
            [self.exe, *cmd.split(), "-c", self.cfg, *flags],
            capture_output=True,
            check=False,
            timeout=4,
        )
        self.data["calls"].append(
            {"cmd": cmd, "start": start, "end": self.now(), "code": proc.returncode}
        )
        check(b"-----BEGIN " not in proc.stdout + proc.stderr, "PEM in CLI output")
        return proc

    def ok(self, cmd, *flags):
        proc = self.call(cmd, *flags)
        check(proc.returncode == 0, cmd)
        return proc.stdout

    def watch(self, stream, instance):
        for line in stream:
            try:
                row = json.loads(line)
            except (UnicodeError, ValueError):
                continue
            if row.get("event") in ("certificate_risk", "certificate_unmonitored"):
                event = {k: row[k] for k in audit.EVENT_FIELDS if k in row}
                event.update(
                    instance=instance, received_us=self.now(), received_ms=utc_ms()
                )
                with self.condition:
                    self.data["logs"].append(event)
                    self.condition.notify_all()

    def wait(self, key, grade, generation=1, instance=1, timeout=2):
        def found():
            return any(
                e["instance"] == instance
                and e["host"] == HOST[key]
                and e["generation"] == generation
                and (
                    e["event"] == "certificate_unmonitored"
                    if grade == "removed"
                    else e["event"] == "certificate_risk" and e["risk"] == grade
                )
                for e in self.data["logs"]
            )

        with self.condition:
            check(
                self.condition.wait_for(found, timeout),
                f"transition {key} {grade} generation {generation}",
            )

    @contextlib.contextmanager
    def running(self, number, stderr=subprocess.PIPE):
        proc = subprocess.Popen(
            [self.exe, "run", "-c", self.cfg],
            cwd=self.folder,
            stdout=subprocess.DEVNULL,
            stderr=stderr,
        )
        reader = None
        if proc.stderr:
            reader = threading.Thread(
                target=self.watch, args=(proc.stderr, number), daemon=True
            )
            reader.start()
        try:
            until = time.monotonic() + 4
            while time.monotonic() < until:
                check(proc.poll() is None, "startup")
                try:
                    with socket.create_connection((IP, self.https), timeout=1):
                        break
                except OSError:
                    time.sleep(0.01)
            else:
                raise TimeoutError("start")
            yield
            self.ok("stop")
            check(proc.wait(timeout=4) == 0, "stop")
            self.data["stopped"].append(not self.sock.exists())
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            if reader:
                reader.join(2)
                check(not reader.is_alive(), "stderr")
                proc.stderr.close()

    def handshake(self, label, key):
        ctx = ssl.create_default_context(cadata=self.root.decode())
        ctx.set_alpn_protocols(["http/1.1"])
        host = HOST[key]
        check(
            ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname, "client trust"
        )
        item = {"host": host, "start": self.now(), "utc": utc_ms()}
        with socket.create_connection((IP, self.https), timeout=2) as raw:
            try:
                stream = ctx.wrap_socket(raw, server_hostname=host)
            except ssl.SSLCertVerificationError:
                raise ValueError("client verification failure") from None
            except ssl.SSLError:
                item["result"] = "refused"
            else:
                with stream:
                    stream.sendall(
                        f"GET / HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode()
                    )
                    response = http.client.HTTPResponse(stream)
                    response.begin()
                    item.update(
                        result="verified",
                        fingerprint=sha(stream.getpeercert(binary_form=True)),
                        resumed=stream.session_reused,
                        alpn=stream.selected_alpn_protocol(),
                        status=response.status,
                        matched=response.read() == host.encode(),
                    )
        item["end"] = self.now()
        self.data["peers"][label] = item

    def metrics(self):
        values = {}
        for line in self.ok("metrics").decode().splitlines():
            if line.startswith(("kubio_certificate_", "kubio_acme_")):
                name, value = line.split()
                values[name.removeprefix("kubio_")] = float(value)
        return values

    def snapshot(self, label):
        begin = utc_ms()
        raw = self.ok("status")
        if label == "initial":
            self.valid_reply = raw
        legacy = json.loads(raw)
        full = self.call("cert status", "--check", "--json")
        brief = json.loads(self.ok("cert status", "--json", "--only-problems"))
        data = json.loads(full.stdout)
        self.data["views"][label] = {
            "begin_ms": begin,
            "end_ms": utc_ms(),
            "generation": legacy["generation"],
            "minimum": legacy["certificate_expires_seconds"],
            "rows": [{k: r[k] for k in audit.FIELDS} for r in legacy["certificates"]],
            "check": full.returncode,
            "summary": {
                k: data[k]
                for k in ("total", "problems", "monitored", "generation", "first_site")
            },
            "order": [[r["host"], r["risk"]] for r in data["certificates"]],
            "problems": [r["host"] for r in brief["certificates"]],
            "metrics": self.metrics(),
            "idle": [legacy[k] for k in ("active_requests", "retired_generations")],
        }

    def publish(self, label):
        self.data["changes"][label] = json.loads(self.ok("cert reload"))

    def manual(self):
        self.configure("initial")
        self.leaf("B", 3600)
        self.leaf("C", 42)
        self.leaf("A1", 10)
        self.install("A1")
        self.install("B")
        self.install("C")
        self.ok("check")
        with self.running(1):
            self.snapshot("initial")
            self.handshake("initial", "A")
            # No management commands. Alarm delivery itself releases each wait.
            self.data["gap_start"] = self.now()
            for risk in ["warning", "critical", "unavailable"]:
                self.wait("A", risk, timeout=8)
                self.handshake(risk, "A")
            self.handshake("other", "B")
            self.data["gap_end"] = self.now()
            self.snapshot("expired")
            self.snapshot("repeat")
            self.leaf("A2", 3)
            self.install("A2")
            self.install("B", wrong=True)
            failure = self.call("cert reload")
            self.data["invalid_bundle"] = [
                failure.returncode,
                b"site[1]" in failure.stderr and b"key_mismatch" in failure.stderr,
            ]
            self.wait("B", "warning")
            self.handshake("bad", "A")
            self.handshake("kept", "B")
            self.snapshot("bad")
            self.install("B")
            self.publish("short")
            self.wait("B", "normal")
            self.handshake("short", "A")
            self.snapshot("short")
            self.publish("same")
            self.snapshot("same")
            self.install("A2", chain=True)
            self.publish("chain")
            self.snapshot("chain")
            self.handshake("chain", "A")
            self.leaf("A3", 85)
            self.install("A3")
            self.publish("restored")
            self.wait("A", "normal")
            self.snapshot("restored")
            self.handshake("restored", "A")
            self.reloads()

    def reloads(self):
        self.configure("policy", "ABp", 120, 20)
        self.ok("reload")
        self.wait("A", "warning", 2)
        self.snapshot("policy")
        text = self.ok("cert status", "--only-problems")
        self.data["operator"] = [
            b"alpha.test" in text,
            b"kubio" in text,
            b"beta.test" not in text,
        ]
        self.ok("reload")
        self.snapshot("identical")
        self.configure("insert", "CBAp", 120, 20)
        self.ok("reload")
        self.wait("C", "warning", 4)
        self.snapshot("insert")
        self.configure("urgent", "CBAp", 120, 50)
        self.ok("reload")
        self.wait("C", "critical", 5)
        self.snapshot("urgent")
        self.configure("invalid", "CBAp", 10, 10)
        self.data["invalid_policy"] = [
            self.call(c).returncode for c in ("check", "reload")
        ]
        self.snapshot("refused")
        self.configure("disable", "cBAp", 120, 50)
        self.ok("reload")
        self.wait("C", "removed", 6)
        self.snapshot("disable")
        self.handshake("disabled", "C")
        self.configure("delete", "Bp", 120, 50)
        self.ok("reload")
        self.wait("A", "removed", 7)
        self.snapshot("delete")
        self.handshake("deleted", "A")
        self.configure("readd", "ABp", 120, 20)
        self.ok("reload")
        self.wait("A", "warning", 8)
        self.snapshot("readd")

    def additional(self):
        with self.running(2):
            self.wait("A", "warning", 1, 2)
            self.snapshot("restart")
            self.configure("relax")
            self.ok("reload")
            self.wait("A", "normal", 2, 2)
            self.snapshot("relax")
            self.handshake("relax", "A")
        self.configure("small", buffer=1)
        with filled_pipe() as (reader, writer), self.running(3, writer):
            for i in range(7):
                self.configure(f"small{i}", warning=120 if i % 2 == 0 else 6, buffer=1)
                self.ok("reload")
            self.snapshot("blocked")
            self.leaf("A4", 600)
            self.install("A4")
            self.publish("blocked")
            self.handshake("blocked", "A")
            self.snapshot("unblocked")
            # Let the writer drain before initiating the final shutdown.
            os.read(reader, 16384)

    def error_cases(self):
        # The owned fixture socket is used only after all servers have exited.
        errors = self.data["cli_errors"] = {}
        flags = ["--json", "--check"]
        errors["absent"] = self.call("cert status", *flags).returncode
        errors["arguments"] = self.call("cert status", "--unknown").returncode
        # Keep all unrelated fields identical to the actual successful reply.
        compatible = json.loads(self.valid_reply)
        legacy = json.loads(self.valid_reply)
        for row in legacy["certificates"]:
            for key in (
                "risk",
                "risk_reasons",
                "action",
                "retry_margin_seconds",
                "observed_at",
            ):
                row.pop(key)
        cases = {
            "malformed": b"{",
            "starting": json.dumps(
                dict(compatible, state="starting", generation=0, ready=0)
            ).encode(),
            "draining": json.dumps(
                dict(compatible, state="draining", draining=1, ready=0)
            ).encode(),
            "old": json.dumps(legacy).encode(),
            # A valid reply plus legal whitespace must exceed the byte limit.
            "oversize": self.valid_reply + b" " * ((4 << 20) + 1),
        }
        for label, payload in cases.items():
            with socket.socket(socket.AF_UNIX) as sock:
                fd = os.open(self.sock.parent, os.O_DIRECTORY)
                try:
                    sock.bind(f"/proc/self/fd/{fd}/{self.sock.name}")
                finally:
                    os.close(fd)
                self.sock.chmod(0o600)
                sock.listen(1)
                sock.settimeout(4)
                with subprocess.Popen(
                    [self.exe, "cert", "status", "-c", self.cfg, *flags],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                ) as proc:
                    with sock.accept()[0] as c:
                        c.settimeout(2)
                        check(
                            c.recv(64).strip() in (b"status", b"cert status"),
                            "read-only",
                        )
                        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                            c.sendall(b"OK\n" + payload + b"\n")
                    errors[label] = proc.wait(timeout=3)
            self.sock.unlink()


def dump(path, value):
    with path.open("x") as f:
        print(json.dumps(value, indent=2, sort_keys=True), file=f)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("kubio", "output", "audit"):
        p.add_argument("--" + key, type=Path)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    if args.audit:
        print(json.dumps(audit.audit(args.audit), sort_keys=True))
        return
    if not args.kubio:
        p.error("--kubio required")
    exe = args.kubio.resolve(strict=True)
    plan = audit.plan(exe)
    if args.output:
        seal = args.output.with_suffix(".plan.json")
        check(not args.output.exists(), "fresh output")
        if args.dry_run:
            dump(seal, plan)
        else:
            check(plan == json.loads(seal.read_text()), "use --dry-run first")
    if args.dry_run:
        print(json.dumps(plan, sort_keys=True))
        return
    old = os.umask(0o077)
    try:
        with tempfile.TemporaryDirectory(prefix="m33.") as d:
            lab = Trial(Path(d), exe)
            result = lab.data
            result["kubio_sha256"] = plan["kubio_sha256"]
            try:
                lab.manual()
                lab.additional()
                lab.error_cases()
            finally:
                result["elapsed_us"] = lab.now()
                if args.output:
                    dump(args.output, result)
    finally:
        os.umask(old)
    stats = audit.evaluate(result)
    print("수동 인증서 위험과 교체 실습")
    print("관측        등급          잔여 초   리프 SHA-256 앞 12자리")
    for label, title in [
        ("initial", "시작"),
        ("expired", "만료"),
        ("bad", "교체 거절"),
        ("short", "임박한 교체"),
        ("same", "같은 파일"),
        ("restored", "복구"),
    ]:
        a = result["views"][label]["rows"][0]
        print(
            f"{title:8} {a['risk']:12} {a['remaining_seconds']:6}   {a['fingerprint_sha256'][:12]}"
        )
    print("무조회 구간 경보", stats["silent_transitions"])
    print("새 TLS 연결에서 복구 인증서와 호스트 이름을 확인했습니다.")


if __name__ == "__main__":
    main()
