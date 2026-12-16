"""Observe TLS-ALPN-01 issuance and repair with three independent loopback CAs."""

import argparse
import contextlib
import hashlib
import http.client
import json
import os
import re
import ssl
import stat
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from m32_auto_audit import CONTRACTS, audit
from m32_pebble import IP, pebble, require

import tls


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def plan(exe):
    here = Path(__file__).parent
    return {
        "schema": "m32-recovery-plan-1",
        "tools": {
            k: {"path": str(p), "sha256": sha(p)}
            for k, p in {
                "kubio": exe,
                "pebble": Path(os.environ["PEBBLE"]),
                "dns": Path(os.environ["CHALLTESTSRV"]),
            }.items()
        },
        "sources": {
            f: sha(here / f)
            for f in ["tls.py", "m32_pebble.py", "m32_auto.py", "m32_auto_audit.py"]
        },
        "cap_s": 76,
        "estimate_s": {"setup": 5, "concurrent_lanes": 45, "cleanup": 3},
        "lifetime_profile_s": 25,
        "invariants": CONTRACTS,
        "observations": [
            "Three independent authorities in parallel. No CA validation bypass or clock changes. Counters parsed in RAM from Pebble. Dedicated TLS-ALPN relay only counts acme-tls/1 in ClientHello.",
            "API gate cuts network while preserving CA, issuance root, challenge validator and on-disk account. Compare account in RAM only.",
            "Fresh verified TLS per sample, no reuse. Pending/expired must fail in server handshake, not merely client validation. UTC seconds for validity. Backoff 5/10s with 1s timestamp granularity. Fail on missing events.",
            "During challenge hold at most four orders for five names. Identical reload three times. Stop or retire while renewing. A write failure after a real validation must leave old file and leaf in service.",
        ],
    }


FIELDS = [
    "source",
    "state",
    "available",
    "version",
    "fingerprint_sha256",
    "not_before",
    "not_after",
    "remaining_seconds",
    "renew_at",
    "retry_at",
    "last_success",
    "last_failure",
    "failure_stage",
    "failure_reason",
    "consecutive_failures",
    "attempts",
    "successes",
    "failures",
]


def fingerprint(raw):
    return hashlib.sha256(raw).hexdigest()


class Service:
    def __init__(self, exe, base, ports, ca, output):
        self.exe = exe
        self.base = base
        self.http, self.https = ports
        self.ca = ca
        self.path = base / "site.toml"
        self.origin = time.monotonic()
        self.output = output
        self.account = None

    def configure(self, n):
        self.names = [f"issued{i}.test" for i in range(n)] + ["localhost"]
        self.path.write_text(
            f'[server]\nhttp_listen="{IP}:{self.http}"\nhttps_listen="{IP}:{self.https}"\n'
            + self.ca.toml
            + "".join(
                f'[[site]]\nhost="{host}"\n[[site.route]]\nrespond={{status=200,body="{host}"}}\n'
                for host in self.names
            )
        )
        self.output["config"].append(sha(self.path))

    def call(self, op, ready=True):
        result = subprocess.run(
            [self.exe, op, "-c", self.path],
            cwd=self.base,
            check=False,
            capture_output=True,
            timeout=3,
        )
        if result.returncode and not ready:
            return b"{}"
        require(not result.returncode, "kubio " + op)
        return result.stdout

    def status(self):
        d = json.loads(self.call("status", ready=False))
        return d if d.get("generation") else None

    def until(self, label, observe, timeout=7, due=0):
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            require(self.proc.poll() is None, "exited before " + label)
            if time.time() >= due - 0.1 and observe():
                return
            time.sleep(min(0.3, max(0.04, due - time.time())))
        raise ValueError("deadline " + label)

    def rows(self):
        d = json.loads(self.call("status"))
        return {c["host"]: c for c in d["certificates"]}

    def first(self):
        return self.rows()[self.names[0]]

    @contextlib.contextmanager
    def run(self):
        with subprocess.Popen(
            [self.exe, "run", "-c", self.path],
            cwd=self.base,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as self.proc:
            try:
                self.until("started", self.status)
                yield
                self.call("stop")
                require(self.proc.wait(timeout=5) == 0, "clean shutdown")
                self.output["stops"] += 1
            finally:
                if self.proc.poll() is None:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait()

    def full(self, i):
        host = self.names[i]
        root = (
            self.base / ".kubio/tls/root.pem" if host == "localhost" else self.ca.root
        )
        sample = {"site": i, "utc": int(time.time())}
        try:
            sock = tls.tls(self.https, host, root)
        except ssl.SSLCertVerificationError:
            raise ValueError("unexpected untrusted or expired leaf") from None
        except ssl.SSLError:
            sample["result"] = "rejected"
            return sample
        with sock:
            sample.update(
                result="verified",
                reused=sock.session_reused,
                fingerprint_sha256=fingerprint(sock.getpeercert(binary_form=True)),
                not_after=ssl.cert_time_to_seconds(sock.getpeercert()["notAfter"]),
                not_before=ssl.cert_time_to_seconds(sock.getpeercert()["notBefore"]),
            )
            sock.sendall(
                f"GET / HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode()
            )
            res = http.client.HTTPResponse(sock)
            res.begin()
            sample.update(status=res.status, right_site=res.read() == host.encode())
        return sample

    def snapshot(self, label):
        d = json.loads(self.call("status"))
        m = self.call("metrics").decode()
        c = d["certificates"]
        rows = []
        for i, name in enumerate(self.names):
            entry = next(x for x in c if x["host"] == name)
            row = {"site": entry["site"], **{k: entry[k] for k in FIELDS}}
            for k, v in row.items():
                if isinstance(v, str):
                    pattern = (
                        "[a-f0-9]{64}"
                        if k == "fingerprint_sha256"
                        else "[a-z0-9_-]{1,48}"
                    )
                    require(
                        re.fullmatch(pattern, v) and v not in m
                        if k == "fingerprint_sha256"
                        else re.fullmatch(pattern, v),
                        "safe certificate field",
                    )
            rows.append(row)
        require(all(name not in m for name in self.names), "host label")
        metrics = {}
        for line in m.splitlines():
            g = re.fullmatch(
                r"kubio_(certificate_(?:available|pending|expired|retry|working))\{site=\"0\"\} (\d+)",
                line,
            ) or re.fullmatch(
                r"kubio_(acme_(?:issue|renew)_(?:success|failure)_total) (\d+)", line
            )
            if g:
                metrics[g[1]] = int(g[2])
        files = {}
        account_path = self.ca.state / "account.json"
        if account_path.exists():
            p = self.ca.state / "names" / "issued0.test" / "bundle.pem"
            files = {"account_mode": stat.S_IMODE(account_path.stat().st_mode)}
            if self.account is None:
                self.account = self.ca.account()
            files["same_account"] = self.account == self.ca.account()
            if p.exists():
                files["bundle_mode"] = stat.S_IMODE(p.stat().st_mode)
                files["directory_mode"] = stat.S_IMODE(p.parent.stat().st_mode)
                # Hash the public leaf only.
                pem = (
                    p.read_bytes().split(b"-----END CERTIFICATE-----", 1)[0]
                    + b"-----END CERTIFICATE-----"
                )
                files["leaf"] = fingerprint(
                    ssl.PEM_cert_to_DER_cert(pem.decode("ascii"))
                )
                files["temp_files"] = len(list(p.parent.glob(".temp-*")))
        event = {
            "ms": round((time.monotonic() - self.origin) * 1000, 3),
            "utc": int(time.time()),
            "config": self.output["config"][-1],
            "instance": self.output["stops"] + 1,
            "fd": len(list(Path(f"/proc/{self.proc.pid}/fd").iterdir())),
            "counts": self.ca.counts(),
            "other_alpn": self.ca.validation.other,
            "drops": self.ca.api.drops,
            "metrics": metrics,
            "certificates": rows,
            "files": files,
            "clients": [self.full(i) for i in range(len(self.names))],
            **{
                k: d[k]
                for k in (
                    "generation",
                    "certificate_expires_seconds",
                    "retired_generations",
                    "runtime_tasks",
                    "active_requests",
                    "upstream_in_use",
                    "upstream_waiting",
                )
            },
        }
        require(label not in self.output["events"], "duplicate event")
        self.output["events"][label] = event
        return rows[0]

    def issue(self, count):
        self.until(
            "all issued",
            lambda: (
                all(c["available"] for c in self.rows().values())
                and self.ca.counts()["valid"] == count
            ),
            10,
        )
        self.snapshot("issued")

    def hold_renewal(self, due, label="renewing"):
        v = self.ca.validation
        v.hold()
        self.until("challenge", v.arrived.is_set, 23, due)
        self.snapshot(label)

    def offline(self, lane, first):
        self.ca.api.offline.set()
        self.until(
            "retry 1", lambda: self.first()["state"] == "retry", 22, first["renew_at"]
        )
        failure = self.snapshot("retry1")
        for _ in range(2):
            self.call("reload")
        self.snapshot("backoff")
        if lane == "late":
            self.until(
                "retry 2",
                lambda: self.first()["consecutive_failures"] == 2,
                9,
                failure["retry_at"],
            )
            self.snapshot("retry2")
            self.until(
                "expiry", lambda: not self.first()["available"], 8, first["not_after"]
            )
            self.snapshot("expired")
        self.ca.api.offline.clear()

    def failed_write(self, first):
        self.hold_renewal(first["renew_at"], "writing")
        directory = self.ca.state / "names" / self.names[0]
        directory.chmod(0o710)
        try:
            self.ca.validation.go.set()
            self.until("write failure", lambda: self.first()["state"] == "retry")
            self.snapshot("retry1")
        finally:
            directory.chmod(0o700)

    def trial(self, lane):
        if lane == "early":
            self.configure(5)
            self.ca.validation.hold()
            with self.run():
                self.until(
                    "four issuing",
                    lambda: (
                        self.ca.counts()["orders"] == 4
                        and self.ca.validation.arrived.is_set()
                    ),
                )
                self.snapshot("held")
                for _ in range(3):
                    self.call("reload")
                self.snapshot("reloaded")
                self.ca.validation.go.set()
                self.issue(5)

        self.configure(1)
        with self.run():
            if lane != "early":
                self.issue(1)
            first = self.snapshot("start")
            if lane == "disk":
                self.failed_write(first)
            else:
                self.offline(lane, first)
            self.until(
                "recovery",
                lambda: (
                    (c := self.first())["state"] == "scheduled"
                    and c["fingerprint_sha256"] != first["fingerprint_sha256"]
                ),
                16,
            )
            self.until(
                "quiescence",
                lambda: (
                    (s := self.status())
                    and s["retired_generations"] == s["active_requests"] == 0
                ),
            )
            recovered = self.snapshot("recovered")
            if lane == "early":
                self.hold_renewal(recovered["renew_at"])
                self.configure(0)
                self.call("reload")
                self.ca.validation.go.set()
                self.until(
                    "retired",
                    lambda: (
                        self.status()["retired_generations"] == 0
                        and self.ca.invalid > 0
                    ),
                )
                self.snapshot("removed")
                self.output["removed_handshake"] = self.retired_rejected()
                self.output["late_challenge_rejected"] = self.ca.invalid
            elif lane == "disk":
                self.hold_renewal(recovered["renew_at"])
                self.snapshot("stopping")
        self.ca.validation.go.set()
        self.output["socket_gone"] = not (self.base / ".kubio/site.toml.sock").exists()
        self.output["same_authority"] = self.ca.root.read_bytes() == self.ca.root_bytes(
            self.ca.management
        )
        self.output["same_account"] = self.ca.account() == self.account
        self.output["elapsed_ms"] = round((time.monotonic() - self.origin) * 1000, 3)

    def retired_rejected(self):
        try:
            tls.tls(self.https, "issued0.test", self.ca.root).close()
        except ssl.SSLCertVerificationError:
            raise ValueError("retired fallback") from None
        except ssl.SSLError:
            return "rejected"
        return "accepted"


def execute(lane, exe, output):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        ports = tls.ports(2)
        with pebble(root, *ports, lifetime=25, challenge="tls-alpn-01") as ca:
            Service(exe, root, ports, ca, output).trial(lane)


def save(path, data):
    with path.open("x") as f:
        print(json.dumps(data, indent=2), file=f)


def main():
    parser = argparse.ArgumentParser()
    for flag in ("kubio", "output", "audit"):
        parser.add_argument("--" + flag, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    os.environ.pop("SSLKEYLOGFILE", None)
    if args.audit:
        print(json.dumps(audit(args.audit)))
        return
    p = plan(args.kubio.resolve())
    seal = args.output.with_suffix(".plan.json")
    if args.dry_run:
        save(seal, p)
        print(json.dumps(p))
        return
    require(p == json.loads(seal.read_text()), "plan")
    data = {
        k: {"config": [], "events": {}, "stops": 0} for k in ["early", "late", "disk"]
    }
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
            ) as e:
                data[k]["error"] = (
                    str(e)
                    if type(e) is ValueError
                    and re.fullmatch("[a-zA-Z0-9 -]{1,64}", str(e))
                    else type(e).__name__
                )
    save(args.output, data)
    for k, row in data.items():
        if "error" in row:
            raise ValueError(f"{k} {row['error']}")
    print(json.dumps(audit(args.output)))


if __name__ == "__main__":
    main()
