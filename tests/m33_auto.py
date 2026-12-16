"""Observe alerts independently of the control socket, using the M32 CA trial."""

import argparse
import contextlib
import http.client
import json
import os
import re
import ssl
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import m32_auto as base
from m32_pebble import pebble, require
from m33_auto_audit import CONTRACTS, GRACE, LANES, audit, replay

import tls


def plan(exe):
    spec = base.plan(exe)
    spec["schema"] = "m33-alert-1"
    for name in ("m33_auto.py", "m33_auto_audit.py"):
        spec["sources"][name] = base.sha(Path(__file__).with_name(name))
    spec["m32_regression"] = spec.pop("invariants")
    spec["invariants"] = CONTRACTS
    spec["grace_s"] = GRACE
    spec["observations"] += [
        "Four active orders and one queue entry at first hold. Require an alert per initial name from grace minus 50ms through grace plus 1200ms after startup.",
        "One recovery per incident and no drops. Require matching transition totals after recovery before the next ordinary renewal.",
        "Freeze the validation gate for five new sites past the grace deadline before permitting first issuance.",
        "Capture whitelisted local JSON transitions and monotonic arrival times independently of status. No queries while waiting for first failure, second failure or expiry.",
        "Expect warning while one pre-expiry retry remains, critical if retry reaches expiry, unavailable after expiry. Never clear until a valid new leaf is active.",
        "Hold the recovery challenge through a retry snapshot. For a pre-expiry retry, warning can escalate to critical at 1/12 lifetime. No false outage.",
        "Origin absolute seconds with 1 second resolution. Compare stderr at_ms to local read timestamp separately. A missing critical event or >1s timer delay invalidates the sample.",
        "Bracket verified full handshakes with local UTC and monotonic clocks. Recheck all M32 service, order and identity invariants.",
    ]
    return spec


def code(s):
    require(re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", s), "unexpected code")
    return s


def number(i):
    require(i is None or type(i) is int, "unexpected number")
    return i


def extra_metrics(text):
    values = {}
    for line in text.splitlines():
        match = re.fullmatch(
            r'kubio_certificate_(risk|retry_at_seconds|retry_margin_seconds|not_after_seconds)\{site="0",source="acme"\} (-?\d+)',
            line,
        ) or re.fullmatch(
            r"kubio_certificate_(event_drops_total|recoveries_total) (\d+)", line
        )
        if match:
            require(match[1] not in values, "duplicate metric")
            values[match[1]] = int(match[2])
        count = re.fullmatch(
            r'kubio_certificate_transitions_total\{risk="([a-z]+)"\} (\d+)', line
        )
        if count:
            values["to_" + count[1]] = int(count[2])
    return values


class Trial(base.Service):
    def __init__(self, *args):
        super().__init__(*args)
        self.output.update(log=[], calls=[], starts=[])
        self.changed = threading.Condition()
        self.stream_error = False

    def configure(self, n):
        super().configure(n)
        with self.path.open("a") as out:
            out.write(f"\n[server.certificate_alerts]\ninitial_grace_seconds={GRACE}\n")
        self.output["config"][-1] = base.sha(self.path)

    def ms(self):
        return round((time.monotonic() - self.origin) * 1000, 3)

    @property
    def instance(self):
        return len(self.output["starts"])

    def call(self, op, ready=True):
        entry = {"op": op, "instance": self.instance, "ms": self.ms()}
        self.output["calls"].append(entry)
        result = super().call(op, ready)
        entry["end_ms"] = self.ms()
        if op == "status":
            self.rows_at_query = json.loads(result).get("certificates", [])
        if op == "metrics":
            self.extra = extra_metrics(result.decode())
        return result

    def watch(self):
        # Retain no raw process output. Only structured timing and policy fields
        # are admitted. The log reader never calls status or makes a TLS request.
        for line in self.proc.stderr:
            received_ms = self.ms()
            utc_ms = time.time_ns() // 1_000_000
            try:
                raw = json.loads(line)
                kind = raw.get("event")
                if kind not in ("certificate_risk", "certificate_job"):
                    continue
                host = raw["host"]
                require(
                    re.fullmatch(r"issued[0-4]\.test|localhost", host),
                    "unexpected site",
                )
                entry = {
                    "instance": self.instance,
                    "ms": received_ms,
                    "received_utc_ms": utc_ms,
                    "event": kind,
                    "host": host,
                    **{
                        k: number(raw[k])
                        for k in ("site", "generation", "version", "at", "at_ms")
                    },
                }
                if kind == "certificate_job":
                    entry["phase"] = code(raw["phase"])
                else:
                    entry.update(
                        previous=code(raw["previous"]) if raw.get("previous") else None,
                        risk=code(raw["risk"]),
                        risk_reasons=[code(v) for v in raw["risk_reasons"]],
                        remaining_seconds=number(raw["remaining_seconds"]),
                        retry_margin_seconds=number(raw["retry_margin_seconds"]),
                    )
                with self.changed:
                    if len(self.output["log"]) >= 512:
                        raise ValueError("event overflow")
                    self.output["log"].append(entry)
                    self.changed.notify()
            except (KeyError, ValueError, TypeError, AttributeError):
                # Permit unrelated, non-JSON process messages.
                if b"certificate_job" in line or b"certificate_risk" in line:
                    with self.changed:
                        self.stream_error = True
                        self.changed.notify()

    def wait_event(self, name, count=1, timeout=10, all_sites=False):
        def observed():
            return (
                self.stream_error
                or sum(
                    e["instance"] == self.instance
                    and (all_sites or e["host"] == "issued0.test")
                    and e.get("risk") == name
                    for e in self.output["log"]
                )
                >= count
            )

        with self.changed:
            require(self.changed.wait_for(observed, timeout), "missing " + name)
            require(not self.stream_error, "bad event")

    @contextlib.contextmanager
    def run(self):
        self.output["starts"].append(self.ms())
        with subprocess.Popen(
            [self.exe, "run", "-c", self.path],
            cwd=self.base,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        ) as self.proc:
            worker = threading.Thread(target=self.watch, daemon=True)
            worker.start()
            try:
                self.until("started", self.status)
                yield
                self.call("stop")
                require(self.proc.wait(timeout=5) == 0, "shutdown")
                self.output["stops"] += 1
            finally:
                if self.proc.poll() is None:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait()
                worker.join(timeout=2)
                require(not worker.is_alive() and not self.stream_error, "event reader")

    def full(self, i):
        # Bracket the actual TLS handshake, separately from the subsequent HTTP exchange.
        name = self.names[i]
        root = (
            self.ca.root if name != "localhost" else self.base / ".kubio/tls/root.pem"
        )
        c = {
            "site": i,
            "begin_ms": self.ms(),
            "begin_utc_ms": time.time_ns() // 1_000_000,
        }
        try:
            conn = tls.tls(self.https, name, root)
        except ssl.SSLCertVerificationError:
            raise ValueError("unexpected trust failure") from None
        except ssl.SSLError:
            c.update(
                utc=int(time.time()),
                end_ms=self.ms(),
                end_utc_ms=time.time_ns() // 1_000_000,
                result="rejected",
            )
            return c
        with conn:
            c.update(
                utc=int(time.time()),
                handshake_ms=self.ms(),
                handshake_utc_ms=time.time_ns() // 1_000_000,
                fingerprint_sha256=base.fingerprint(conn.getpeercert(binary_form=True)),
                result="verified",
                reused=conn.session_reused,
                not_after=ssl.cert_time_to_seconds(conn.getpeercert()["notAfter"]),
                not_before=ssl.cert_time_to_seconds(conn.getpeercert()["notBefore"]),
            )
            conn.sendall(
                f"GET / HTTP/1.1\r\nHost: {name}\r\nConnection: close\r\n\r\n".encode()
            )
            response = http.client.HTTPResponse(conn)
            response.begin()
            c.update(
                status=response.status,
                right_site=response.read() == name.encode(),
                end_ms=self.ms(),
                end_utc_ms=time.time_ns() // 1_000_000,
            )
        return c

    def snapshot(self, label):
        if label == "reloaded":
            self.wait_event("unavailable", 5, timeout=3.5, all_sites=True)
        first = super().snapshot(label)
        frame = self.output["events"][label]
        frame["extra"] = self.extra
        for row, raw in zip(frame["certificates"], self.rows_at_query, strict=True):
            row.update(
                observed_at=number(raw["observed_at"]),
                risk=code(raw["risk"]),
                action=code(raw["action"]),
                risk_reasons=[code(v) for v in raw["risk_reasons"]],
                retry_margin_seconds=number(raw["retry_margin_seconds"]),
            )
        return first

    def offline(self, lane, first):
        self.ca.api.offline.set()
        self.wait_event("warning", timeout=22)
        failure = self.snapshot("retry1")
        for _ in range(2):
            self.call("reload")
        self.snapshot("backoff")
        if lane == "late":
            self.wait_event("critical")
            failure = self.snapshot("retry2")
            self.wait_event("unavailable")
            self.snapshot("expired")
        self.ca.api.offline.clear()
        self.retry(failure)

    def failed_write(self, first):
        self.hold_renewal(first["renew_at"], "writing")
        directory = self.ca.state / "names" / self.names[0]
        directory.chmod(0o710)
        try:
            self.ca.validation.go.set()
            self.wait_event("warning")
            failure = self.snapshot("retry1")
        finally:
            directory.chmod(0o700)
        self.retry(failure)

    def retry(self, failure):
        self.hold_renewal(failure["retry_at"], "retrying")
        self.ca.validation.go.set()


def execute(lane, exe, output):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        ports = tls.ports(2)
        with pebble(root, *ports, lifetime=25, challenge="tls-alpn-01") as ca:
            Trial(exe, root, ports, ca, output).trial(lane)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("kubio", "output", "audit", "replay"):
        parser.add_argument("--" + flag, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    os.environ.pop("SSLKEYLOGFILE", None)
    if args.replay or args.audit:
        print(json.dumps(replay(args.replay) if args.replay else audit(args.audit)))
        return
    if not args.kubio or not args.output:
        parser.error(
            "Use --kubio PATH --output FILE, --audit FILE, or --replay M32_FILE"
        )
    spec = plan(args.kubio.resolve())
    seal = args.output.with_suffix(".plan.json")
    if args.dry_run:
        base.save(seal, spec)
        print(json.dumps(spec))
        return
    require(not args.output.exists() and spec == json.loads(seal.read_text()), "plan")
    data = {k: {"config": [], "events": {}, "stops": 0} for k in LANES}
    with ThreadPoolExecutor(max_workers=3) as pool:
        pending = {
            k: pool.submit(execute, k, args.kubio.resolve(), v) for k, v in data.items()
        }
        for k, job in pending.items():
            try:
                job.result()
            except (
                ValueError,
                OSError,
                subprocess.SubprocessError,
                KeyError,
                TypeError,
                AssertionError,
                http.client.HTTPException,
                StopIteration,
                RuntimeError,
            ) as e:
                data[k]["error"] = (
                    str(e)
                    if type(e) is ValueError
                    and re.fullmatch("[a-zA-Z0-9 -]{1,64}", str(e))
                    else type(e).__name__
                )
    base.save(args.output, data)
    print(json.dumps(audit(args.output)))


if __name__ == "__main__":
    main()
