"""Run the order service rehearsal on loopback. Only --mixed enables scheduled traffic."""

import argparse
import contextlib
import gzip
import importlib.util
import json
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(ROOT / "tests"), str(HERE.parent / "m32")]
from m27_reference import request
from m32_orders import Client, at, until
from orders import GROUP, IP, PATH, USER
from tls import ports, tls

import replay
from service import HOST, INDEX, OTHER, POST, Shop, revision
from workload import pattern

sys.path.insert(0, str(HERE.parent / "m33"))
spec = importlib.util.spec_from_file_location(
    "leaf_fixture", HERE.parent / "m33/demo.py"
)
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
sys.path.pop(0)
sha, pem = fixture.sha, fixture.pem


def write(path, data):
    with path.open("x") as f:
        json.dump(data, f, separators=(",", ":"), sort_keys=True, allow_nan=False)
        f.write("\n")


def config(root, lab, kubio):
    http, https = ports(2)
    cfg = root / "shop.toml"
    (root / "public").mkdir()
    (root / "public/index.html").write_bytes(INDEX)
    (root / "public/external").symlink_to(root / "outside")
    (root / "outside").write_text("boundary")
    sockets = {
        "HTTP": http,
        "HTTPS": https,
        "AUTH": lab.ports["auth"],
        "FIRST": lab.ports["A"],
        "SECOND": lab.ports["B"],
    }
    text = (HERE / "orders.toml.in").read_text()
    for label, number in sockets.items():
        text = text.replace(f"@{label}@", f"{IP}:{number}")
    cfg.write_text(text)
    return cfg, https, sockets, text


class Trial:
    def __init__(self, kubio, root, lab, data):
        self.kubio, self.lab, self.data, self.root = kubio, lab, data, root
        self.cfg, self.port, self.sockets, self.original = config(root, lab, kubio)
        self.trust = root / "ca.pem"
        ca, key = fixture.issue("Lab", int(time.time()) + 86400 * 90)
        self.trust.write_bytes(ca.public_bytes(pem.Encoding.PEM))
        self.leaves = {}
        data.update(
            lab.data,
            tls={},
            leaves={},
            operations=[],
            samples={},
            client=[],
            windows={},
            requests=[],
            ports=self.sockets,
            start_utc=time.time(),
            secret_hits=0,
        )
        self.serial = 0
        for label, host in (("old", HOST), ("other", OTHER), ("new", HOST)):
            cert, leaf_key = fixture.issue(host, int(time.time()) + 86400 * 30, ca, key)
            self.leaves[label] = (
                cert.public_bytes(pem.Encoding.PEM),
                leaf_key.private_bytes(
                    pem.Encoding.PEM, pem.PrivateFormat.PKCS8, pem.NoEncryption()
                ),
            )
            data["leaves"][label] = {
                "host": host,
                "fingerprint": sha(cert.public_bytes(pem.Encoding.DER)),
                "begin": int(cert.not_valid_before_utc.timestamp()),
                "end": int(cert.not_valid_after_utc.timestamp()),
            }
        self.install("old")
        self.install("other")

    def install(self, label):
        name = "other" if label == "other" else "orders"
        for suffix, content in zip(("pem", "key"), self.leaves[label], strict=True):
            temp = self.root / "publish"
            temp.write_bytes(content)
            temp.chmod(0o600)
            temp.replace(self.root / f"{name}.{suffix}")

    def call(self, command, *, reject=False):
        started = self.lab.now()
        p = subprocess.run(
            [self.kubio, *command.split(), "-c", self.cfg],
            capture_output=True,
            check=False,
            timeout=3,
        )
        if command != "status":
            self.data["operations"].append(
                {
                    "command": command,
                    "start": started,
                    "end": self.lab.now(),
                    "code": p.returncode,
                    "config": sha(self.cfg.read_bytes()),
                }
            )
        if p.returncode and command == "status":
            return None
        if bool(p.returncode) != reject:
            raise RuntimeError(f"unexpected result of {command}")
        return json.loads(p.stdout) if command == "status" else None

    def sample(self, name, quiet=False):
        start = self.lab.now()
        s = self.call("status")
        if not s or not s.get("ready") or not s.get("certificates"):
            return None
        keys = (
            "active_requests",
            "upstream_in_use",
            "retired_generations",
            "upstream_waiting",
            "connections",
            "auth_jobs_active",
        )
        if quiet and any(s[k] for k in keys):
            return None
        end = self.lab.now()
        r = {
            k: s[k]
            for k in (
                *keys,
                "runtime_tasks",
                "generation",
                "requests_total",
                "retired_aborted_total",
                "reload_success_total",
                "reload_failure_total",
            )
        }
        mem = {
            line.split()[0][:-1]: int(line.split()[1])
            for line in (self.proc / "smaps_rollup").read_text().splitlines()
            if line.startswith(("Pss:", "Rss:"))
        }
        r.update(
            start=start,
            end=end,
            healthy=s["targets"][0],
            policy=s["passive_policies"][0],
            pss_kib=mem["Pss"],
            rss_kib=mem["Rss"],
            fd=len(list((self.proc / "fd").iterdir())),
            upstream=self.lab.connections(),
            certs={x["host"]: x["fingerprint_sha256"] for x in s["certificates"]},
        )
        self.data["samples"][name] = r
        return r

    @contextlib.contextmanager
    def run(self):
        self.call("check")
        with (
            tempfile.TemporaryFile() as log,
            subprocess.Popen(
                [self.kubio, "run", "-c", self.cfg],
                stdout=subprocess.DEVNULL,
                stderr=log,
            ) as p,
        ):
            self.proc = Path(f"/proc/{p.pid}")
            try:
                until(lambda: self.sample("start"), 3, "startup")
                yield
                until(lambda: self.sample("quiet", quiet=True), 3, "drain")
                self.call("stop")
                self.data["exit"] = p.wait(timeout=4)
                until(lambda: not any(self.lab.connections().values()), 2, "peer close")
                self.data["cleanup"] = {
                    "upstream": self.lab.connections(),
                    "process_gone": not self.proc.exists(),
                    "socket_gone": not (self.root / ".kubio/shop.toml.sock").exists(),
                }
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()
                log.seek(0)
                self.data["secret_hits"] += self.lab.secret_hits(log.read())

    def connect(self, tag, host=HOST):
        s = tls(self.port, host, self.trust)
        self.data["tls"][tag] = {
            "us": self.lab.now(),
            "utc": time.time(),
            "host": host,
            "fingerprint": sha(s.getpeercert(binary_form=True)),
            "resumed": s.session_reused,
            "alpn": s.selected_alpn_protocol(),
            "port": s.getsockname()[1],
        }
        return s

    def site(self, name, host=OTHER):
        with self.connect(name, host) as sock:
            self.once(sock, name, kind="second", host=host)

    def next_id(self):
        self.serial += 1
        return self.serial

    def once(self, sock, phase, kind="post", host=HOST, conn=None):
        return self.send(
            sock, self.next_id(), phase, kind, host, conn or phase, self.lab.now(), 0
        )

    def send(self, sock, i, phase, kind, host, conn, due, slot):
        lab = self.lab
        specials = {
            "public": "/public",
            "static": "/index.html",
            "spa": "/basket/1",
            "api404": "/api/no",
            "range": "/index.html",
            "gzip": "/index.html",
            "conditional": "/index.html",
            "boundary": "/external",
            "second": PATH,
        }
        body, headers = b"", {}
        if kind not in specials:
            lab.intents[i] = kind
            injected = phase == "impact" and slot in (0, 99)
            headers, body = lab.issue(
                i,
                status=503 if injected else 200,
                deny=kind in ("deny", "refused_post"),
            )
            if kind not in POST:
                body = b""
        if kind == "range":
            headers["Range"] = "bytes=5-16"
        if kind == "gzip":
            headers["Accept-Encoding"] = "gzip"
        if kind == "conditional":
            headers["If-None-Match"] = self.etag
        method = "POST" if kind in POST else "GET"
        t1 = lab.now()
        with request(
            sock,
            specials.get(kind, PATH),
            headers.items(),
            body,
            host=host,
            method=method,
        ) as r:
            buf = r.read()
            if kind == "static" and phase == "check":
                self.etag = r.getheader("etag")
            compressed = r.getheader("Content-Encoding") == "gzip"
            plain = gzip.decompress(buf) if compressed else buf
            peer = r.getheader("X-Peer")
            clean = not any(
                r.getheader(k) is not None
                for k in (
                    USER,
                    GROUP,
                    "Authorization",
                    "Cookie",
                    "Remote-User",
                    "Remote-Groups",
                )
            )
            rec = {
                "id": i,
                "phase": phase,
                "slot": slot,
                "kind": kind,
                "conn": conn,
                "method": method,
                "due": due,
                "start": t1,
                "port": sock.getsockname()[1],
                "status": r.status,
                "bytes": len(buf),
                "response": sha(plain),
                "clean": clean,
                "compressed": compressed,
                "html": (r.getheader("Content-Type") or "").startswith("text/html"),
                "revision": revision(r.headers.get_all("X-Revision")),
                "peer": peer if peer in ("A", "B") else None,
                "sent": len(body),
                "end": lab.now(),
            }
        self.data["requests"].append(rec)
        return rec

    def batch(self, pool, connections, phase, rate):
        start = self.lab.now() + 20_000
        batch = [(self.next_id(), kind) for kind in pattern()]
        elapsed = time.process_time_ns()

        def lane(index):
            for n in range(index, len(batch), len(connections)):
                due = start + n * 1_000_000 // rate
                at(self.lab, due)
                i, kind = batch[n]
                self.send(
                    connections[index], i, phase, kind, HOST, f"lane{index}", due, n
                )

        list(pool.map(lane, range(len(connections))))
        finish = self.lab.now()
        cpu = time.process_time_ns() - elapsed
        self.data["windows"][phase] = {
            "start": start,
            "end": finish,
            "rate": rate,
            "combined_cpu_ns": cpu,
        }
        return sorted(
            (r for r in self.data["requests"] if r["phase"] == phase),
            key=lambda r: r["id"],
        )

    def stages(self, stack, mixed, save_choice):
        # Separate TLS connections keep intentionally rejected POST bodies off persistent lanes.
        for kind in ("refused_post", "offline"):
            with self.connect(kind) as s:
                self.once(s, kind, kind)
        self.site("other_before")
        old = stack.enter_context(self.connect("old"))
        for kind in (
            "static",
            "conditional",
            "range",
            "gzip",
            "boundary",
            "spa",
            "api404",
            "public",
            "get",
            "post",
            "deny",
        ):
            self.once(old, "check", kind, conn="old")
        if mixed:
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=4))
            conns = [stack.enter_context(self.connect(f"lane{i}")) for i in range(4)]
            self.batch(pool, conns, "pilot", 100)
            choice = replay.select(self.data)
            choice["committed_us"] = self.lab.now()
            self.data["selection"] = choice
            save_choice(choice)
            rate = choice["rate"]
            if not rate:
                raise RuntimeError("pilot rejected")
        self.sample("warm")
        if mixed:
            self.batch(pool, conns, "normal", rate)
            first, last = self.batch(pool, conns, "impact", rate)[::99]
        else:
            first = self.once(old, "impact", conn="old")
            at(self.lab, first["end"] + 950_000)
            last = self.send(
                old, self.next_id(), "impact", "post", HOST, "old", self.lab.now(), 99
            )
        self.sample("excluded")
        self.once(old, "standby_first", conn="old")
        stream = stack.enter_context(
            contextlib.closing(
                Client(self.port, self.trust, self.lab, "events", self.data)
            )
        )
        i = self.next_id()
        self.lab.intents[i] = "sse"
        rec = stream.send(i, stream=True)
        self.sample("held")
        self.install("new")
        self.call("cert reload")
        self.sample("rotated")
        self.site("other_after")
        with self.connect("fresh") as new:
            self.once(new, "fresh")
        if mixed:
            self.batch(pool, conns, "standby", rate)
        # Establish a lower bound on return, then observe the first successful new request.
        at(self.lab, first["end"] + 4_760_000)
        self.sample("still_down")
        self.once(old, "standby_last", conn="old")
        at(self.lab, first["end"] + 5_120_000)
        self.sample("partial")
        self.once(old, "first_back", conn="old")
        at(self.lab, last["end"] + 5_120_000)
        self.sample("clear")
        if mixed:
            self.batch(pool, conns, "recovered", rate)
        self.once(old, "recovered_post", conn="old")
        for label, text in (
            ("update", self.original.replace('"v1"', '"v2"')),
            ("invalid", self.original.replace("max_fails = 2", "max_fails = 0")),
            ("rollback", self.original),
        ):
            candidate = self.root / "next"
            candidate.write_text(text)
            candidate.replace(self.cfg)
            self.call("reload", reject=label == "invalid")
            self.sample(label)
            self.once(old, label, conn="old")
            with self.connect("fresh_" + label) as new:
                self.once(new, label, conn="fresh_" + label)
        stream.finish(rec)
        with self.connect("uncertain") as s:
            self.once(s, "uncertain", "uncertain")
        self.once(old, "last", conn="old")
        self.sample("recovery")


def measure(binary, mixed, save, data):
    with tempfile.TemporaryDirectory() as folder, Shop() as lab:
        test = Trial(binary, Path(folder), lab, data)
        with test.run(), contextlib.ExitStack() as cleanup:
            test.stages(cleanup, mixed, save)
    data["secret_hits"] += lab.secret_hits(json.dumps(data).encode())


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--kubio", type=Path)
    p.add_argument("--output", type=Path)
    p.add_argument("--audit", type=Path)
    p.add_argument("--mixed", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    if args.audit:
        print(json.dumps(replay.audit(args.audit), sort_keys=True))
        return
    if not args.kubio:
        p.error("--kubio required")
    cap = 40 if args.mixed else 20
    binary = args.kubio.resolve()
    file_list = [
        *HERE.glob("*.py"),
        HERE / "orders.toml.in",
        HERE.parent / "m32/orders.py",
        HERE.parent / "m33/demo.py",
        HERE.parent / "m33/manual_audit.py",
        *(
            ROOT / "tests" / f"{name}.py"
            for name in (
                "m32_orders",
                "m32_pebble",
                "m32_order_audit",
                "m27_reference",
                "tls",
            )
        ),
    ]
    plan = {
        "schema": "kubio.m35.shop.v1",
        "binary": sha(binary.read_bytes()),
        "sources": {
            str(f.relative_to(ROOT)): sha(f.read_bytes()) for f in sorted(file_list)
        },
        "mixed": args.mixed,
        "cap_s": cap,
        "estimated_s": {
            "setup": 2,
            "checks": 1,
            "pilot_normal_impact": 5 if args.mixed else 1,
            "standby_rotation_and_expiry": 6,
            "recovery": 2 if args.mixed else 0,
            "reload_shutdown_cleanup": 2,
        },
        "expected": replay.CONTRACT,
        "profile": pattern(),
        "pilot_rule": replay.PILOT,
    }
    out = args.output
    if out:
        seal = out.with_suffix(".plan.json")
        choice = out.with_suffix(".choice.json")
        if args.dry_run:
            write(seal, plan)
        elif out.exists() or choice.exists() or json.loads(seal.read_text()) != plan:
            p.error("new output and matching --dry-run required")
    if args.dry_run:
        print(json.dumps(plan, sort_keys=True))
        return

    def stop(*_):
        raise TimeoutError("trial budget")

    def save(value):
        if out:
            write(choice, value)
        print("선택한 혼합 부하", value["rate"], "건/초", flush=True)

    data = {"binary": plan["binary"], "mixed": args.mixed}
    start = time.monotonic()
    signal.signal(signal.SIGALRM, stop)
    signal.alarm(cap - 5)
    try:
        measure(binary, args.mixed, save, data)
    except BaseException as exc:
        data["failure"] = type(exc).__name__
        raise
    finally:
        signal.alarm(0)
        data["elapsed"] = round(time.monotonic() - start, 6)
        if out:
            write(out, data)
    result = replay.audit(out) if out else replay.check(data)
    print("검사 통과", result["contracts"], "건")
    print("A 업무 실패 2회 → B 수신과 SSE 유지 → 인증서 교체 → A 복귀")
    print("설정 세대 1 → 2 → 잘못된 변경 거절 → 3(원복), 허가와 은퇴 세대 회수")
    print("응답이 끊긴 주문은 원점 수신 1회, 처리 결과 미확정, 자동 재전송 0회")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
