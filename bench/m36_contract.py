"""M36. Exercise cold origin pools, CA replacement and the B regression suites.

Uses only disposable loopback fixtures. Never preserve commands with private
paths, certificate material, server stderr, request headers or raw responses.
"""

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import median

from m35_first import CORE, ROOT, SUITES, sha

sys.path.insert(0, str(ROOT / "tests"))
from tls import openssl

IP = "127.0.0.1"
ARMS = "KBBKBKKB"
CAP = 33
REGRESS = {
    **SUITES,
    "m21_edges": ["POST once", "128 slots", "TLS rollback", "shutdown race OK"],
    "default": CORE,
    "lean": CORE,
}
RACE = [f"/{pool}/{i}" for pool in ("parallel", "parallelsecure") for i in range(4)]
WS = {"/plain/ws", "/secure/ws"}
FIELDS = [
    "generation",
    "active_requests",
    "retired_generations",
    "upstream_in_use",
    "upstream_waiting",
    "active_probes",
    "probes_total",
    "probe_failures_total",
    "reload_failure_total",
    "reload_success_total",
    "retired_aborted_total",
]
BOOK = {
    "http": "HTTP origin receives a cold GET and the correct authority",
    "tls": "TLS origin receives a non-resumed ALPN HTTP/1.1 exchange",
    "websocket": "HTTP and HTTPS origins upgrade and echo a masked frame",
    "mixed": "round-robin alternates clear and verified TLS targets",
    "probe": "one successful probe at the origin per generation",
    "parallel": "two pools, four initial requests each, all backends receive before release",
    "isolation": "correct CA and alternate CA on distinct pools, no public-root fallback",
    "check": "invalid bundle and HTTP-only ca_file rejected before serving",
    "reload": "invalid reload preserves the previous generation",
    "replace": "same bundle path A to B rejects leaf A then B to A recovers",
    "cancel": "reload while first response is open, abort and observe peer close and recovery",
    "quiet": "no queue, old generation, failed probe, abort by retirement or permit left",
}


def layout(work):
    bins = {a: work / a / "target/release/kubio" for a in "KB"}
    for name, d in [("default", "B"), ("lean", "lean")]:
        root = work / d / "target/debug"
        bins[name + "_debug"] = root / "kubio"
        files = [
            p
            for p in root.rglob("integration-*")
            if p.is_file() and not p.suffix and os.access(p, os.X_OK)
        ]
        assert len(files) == 1, "expected one prebuilt integration test per output tree"
        bins[name] = files[0]
    return bins


def sources():
    return {
        str(p.relative_to(ROOT)): sha(p)
        for p in [
            Path(__file__).resolve(),
            ROOT / "bench/m35_first.py",
            ROOT / "tests/integration.rs",
            *(
                ROOT / "tests" / (name + ".py")
                for name in ["core", "m21_edges", *SUITES]
            ),
        ]
    }


def plan(work, bins):
    inputs = sources()
    for name, digest in inputs.items():
        if name.startswith("tests/"):
            assert sha(work / "B" / name) == digest
    return {
        "schema": "kubio.transport.1",
        "arms": ARMS,
        "cap_s": CAP,
        "allocation_s": {
            "setup": 2,
            "cold": 12,
            "parallel_regression": 15,
            "cleanup": 4,
        },
        "expected": BOOK,
        "markers": REGRESS,
        "sources": inputs,
        "config_template": config({"front": 1, "plain": 2, "a": 3, "b": 4}),
        "builds": {name: sha(path) for name, path in bins.items()},
    }


def config(ports):
    plain = f"http://{IP}:{ports['plain']}"
    a = f"https://{IP}:{ports['a']}"
    b = f"https://{IP}:{ports['b']}"
    defs = [
        ("plain", [plain], None),
        ("secure", [a], "a/ca.pem"),
        ("mixed", [plain, a], "a/ca.pem"),
        ("rotating", [a], "bundle.pem"),
        ("wrong", [a], "b/ca.pem"),
        ("other", [b], "b/ca.pem"),
        ("publicroots", [a], None),
        ("parallel", [plain], None),
        ("parallelsecure", [a], "a/ca.pem"),
        ("health", [plain], None),
        ("cancel", [plain], None),
    ]
    lines = [f'[server]\nhttp_listen="{IP}:{ports["front"]}"']
    for name, urls, trust in defs:
        lines.extend(
            [
                f"[upstream.{name}]",
                f"targets={json.dumps(urls)}",
                "passive_health=false",
            ]
        )
        if trust:
            lines.append(f'ca_file="{trust}"')
        if name == "health":
            lines.extend(
                [
                    'health_path="/probe"',
                    "health_interval_ms=60000",
                    'health_headers={X-Probe="test"}',
                ]
            )
    lines.append('[[site]]\nhost="cold.test"\ntls="off"')
    for name, _, _ in defs:
        lines.append(f'[[site.route]]\npath_prefix="/{name}"\nupstream="{name}"')
    return "\n".join(lines) + "\n"


def pick():
    with socket.socket() as sock:
        sock.bind((IP, 0))
        return sock.getsockname()[1]


def write(path, data):
    with path.open("x") as f:
        json.dump(data, f, sort_keys=True, indent=2, allow_nan=False)
        print(file=f)


def read(path):
    return json.loads(path.read_bytes())


def uptick():
    return time.monotonic_ns() // 1000


def payload(peer, path):
    return (peer + " " + path).encode()


@contextlib.asynccontextmanager
async def connection(reader, writer):
    try:
        yield reader, writer
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()


class Trial:
    def __init__(self, base, binary, row):
        self.base = base
        self.binary = binary
        self.row = row
        self.file = base / "trial.toml"
        self.bundle = base / "bundle.pem"
        self.calls = row["received"] = []
        self.requests = row["sent"] = []
        self.snapshots = row["snapshots"] = []
        self.controls = row["control"] = []
        self.ports = row["ports"] = {}
        self.gate = asyncio.Event()
        self.aborted = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.errors = row["origin_errors"] = []
        self.peers = set()

    def now(self):
        return uptick() - self.epoch

    async def origin(self, peer, reader, writer):
        task = asyncio.current_task()
        self.peers.add(task)
        try:
            async with connection(reader, writer):
                head = await reader.readuntil(b"\r\n\r\n")
                first, *headers = head.decode("ascii").strip().split("\r\n")
                method, path, proto = first.split()
                tls = writer.get_extra_info("ssl_object")
                fields = {
                    k.lower(): v.strip() for k, v in (s.split(":", 1) for s in headers)
                }
                row = {
                    "peer": peer,
                    "path": path,
                    "at": self.now(),
                    "method": method,
                    "version": proto,
                    "correct_host": fields.get("host") == f"{IP}:{self.ports[peer]}",
                    "alpn": tls.selected_alpn_protocol() if tls else None,
                    "tls": tls is not None,
                    "resumed": tls.session_reused if tls else None,
                    "probe": fields.get("x-probe") == "test",
                }
                self.calls.append(row)
                if path in RACE:
                    if sum(r["path"] in RACE for r in self.calls) == len(RACE):
                        self.gate.set()
                    await self.gate.wait()
                row["reply"] = self.now()
                if path in WS:
                    assert fields["upgrade"].lower() == "websocket"
                    writer.write(
                        b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n\r\n"
                    )
                    await writer.drain()
                    assert await reader.readexactly(8) == b"\x81\x82\x01\x02\x03\x04ik"
                    row["echo"] = self.now()
                    writer.write(b"\x81\x02hi")
                elif path == "/cancel/start":
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 65536\r\n\r\nx")
                    await writer.drain()
                    # The downstream has closed. A subsequent body write also
                    # detects implementations that learn about FIN on flush.
                    await self.cancelled.wait()
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                        while True:
                            try:
                                assert not await asyncio.wait_for(reader.read(1), 0.025)
                                break
                            except TimeoutError:
                                writer.write(b"y")
                                await writer.drain()
                    row["peer_closed"] = self.now()
                    self.aborted.set()
                    return
                else:
                    body = payload(peer, path)
                    writer.write(
                        f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                        + body
                    )
                await writer.drain()
        except (
            AssertionError,
            OSError,
            ValueError,
            EOFError,
            KeyError,
            asyncio.LimitOverrunError,
        ) as exc:
            self.errors.append(type(exc).__name__)
        finally:
            self.peers.remove(task)

    async def snapshot(self, gen, held=False):
        async with asyncio.timeout(2):
            while True:
                r, w = await asyncio.open_unix_connection(
                    self.base / ".kubio/trial.toml.sock"
                )
                async with connection(r, w):
                    w.write(b"status\n")
                    assert await r.readline() == b"OK\n"
                    data = json.loads(await r.read())
                if (
                    data["generation"] == gen
                    and data["probes_total"] == gen
                    and data["active_probes"] == 0
                    and data["upstream_in_use"] == int(held)
                    and data["active_requests"] == int(held)
                    and data["retired_generations"] == int(held)
                ):
                    self.snapshots.append(
                        dict(at=self.now(), **{k: data[k] for k in FIELDS})
                    )
                    return
                await asyncio.sleep(0.004)

    async def cli(self, verb, valid):
        p = await asyncio.create_subprocess_exec(
            self.binary,
            verb,
            "-c",
            self.file,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, err = await asyncio.wait_for(p.communicate(), 2)
        finally:
            if p.returncode is None:
                p.kill()
                await p.wait()
        self.controls.append(
            {
                "at": self.now(),
                "verb": verb,
                "exit": p.returncode,
                "config": sha(self.file),
                "bundle": sha(self.bundle),
                "ca_error": b"ca_file" in err,
            }
        )
        assert p.returncode == int(not valid)
        assert valid or b"ca_file" in err

    async def request(self, path, *, hold=False):
        rec = {"path": path, "start": self.now()}
        self.requests.append(rec)
        reader, writer = await asyncio.open_connection(IP, self.ports["front"])
        async with connection(reader, writer):
            extra = (
                "Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
                if path in WS
                else "Connection: close\r\n"
            )
            writer.write(
                f"GET {path} HTTP/1.1\r\nHost: cold.test\r\n{extra}\r\n".encode()
            )
            await writer.drain()
            head = await reader.readuntil(b"\r\n\r\n")
            rec.update(headers=self.now(), code=int(head.split()[1]))
            if path in WS:
                assert b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=" in head
                writer.write(b"\x81\x82\x01\x02\x03\x04ik")
                body = await reader.readexactly(4)
            elif hold:
                body = await reader.readexactly(1)
                rec["held"] = self.now()
                self.bundle.write_bytes((self.base / "b/ca.pem").read_bytes())
                await self.cli("reload", True)
                await self.snapshot(2, held=True)
            else:
                body = await reader.read()
            rec.update(end=self.now(), body=hashlib.sha256(body).hexdigest())

    async def exercise(self, proc):
        while True:
            assert proc.returncode is None
            try:
                _reader, writer = await asyncio.open_connection(IP, self.ports["front"])
            except ConnectionRefusedError:
                await asyncio.sleep(0.0005)
            else:
                self.row["ready"] = self.now()
                writer.close()
                await writer.wait_closed()
                break
        for path in PRE:
            await self.request(path)
        await asyncio.gather(*(self.request(path) for path in RACE))
        await self.snapshot(1)
        self.bundle.write_bytes(b"no certificate\n")
        await self.cli("check", False)
        await self.cli("reload", False)
        await self.request("/rotating/preserved")
        await self.request("/cancel/start", hold=True)
        self.cancelled.set()
        await asyncio.wait_for(self.aborted.wait(), 2)
        for path in SECOND:
            await self.request(path)
        await self.snapshot(2)
        self.bundle.write_bytes((self.base / "a/ca.pem").read_bytes())
        await self.cli("reload", True)
        await self.request("/rotating/recovered")
        await self.snapshot(3)
        self.file.write_text(invalid_config(self.ports))
        await self.cli("check", False)
        await self.cli("reload", False)
        await self.request("/rotating/final")
        await self.snapshot(3)

    async def run(self):
        async with contextlib.AsyncExitStack() as stack:
            for peer in ("plain", "a", "b"):
                ctx = None
                if peer != "plain":
                    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    ctx.load_cert_chain(
                        self.base / peer / "leaf.pem", self.base / peer / "leaf.key"
                    )
                    ctx.set_alpn_protocols(["http/1.1"])
                server = await stack.enter_async_context(
                    await asyncio.start_server(
                        lambda r, w, k=peer: self.origin(k, r, w), IP, 0, ssl=ctx
                    )
                )
                self.ports[peer] = server.sockets[0].getsockname()[1]
            self.ports["front"] = pick()
            self.bundle.write_bytes((self.base / "a/ca.pem").read_bytes())
            self.file.write_text(config(self.ports))
            self.row["config"] = sha(self.file)
            self.epoch = uptick()
            proc = await asyncio.create_subprocess_exec(
                self.binary,
                "run",
                "-c",
                self.file,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                assert self.binary.samefile(f"/proc/{proc.pid}/exe")
                async with asyncio.timeout(4):
                    await self.exercise(proc)
                assert sha(Path(f"/proc/{proc.pid}/exe")) == self.row["binary"]
            finally:
                if proc.returncode is None:
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 2)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
                self.row["exit"] = proc.returncode
                self.row["end"] = self.now()
            if self.peers:
                await asyncio.wait_for(asyncio.gather(*self.peers), 1)
            assert not self.errors, self.errors


def invalid_config(ports):
    return config(ports).replace(
        "[upstream.plain]", '[upstream.plain]\nca_file="bundle.pem"'
    )


PRE = [
    "/plain/cold",
    "/secure/tls",
    "/plain/ws",
    "/secure/ws",
    "/mixed/0",
    "/mixed/1",
    "/rotating/initial",
    "/other/right",
    "/wrong/reject",
    "/publicroots/reject",
    "/health/normal",
]
SECOND = ["/rotating/reject", "/secure/still", "/other/still", "/cancel/reuse"]


def expect_target(path):
    route = path.split("/")[1]
    if route == "mixed":
        return "plain" if path.endswith("/0") else "a"
    if route == "other":
        return "b"
    if route in ("secure", "rotating", "parallelsecure"):
        return "a"
    return "plain"


def audit_trial(row, trust):
    assert row["exit"] == 0
    assert row["config"] == hashlib.sha256(config(row["ports"]).encode()).hexdigest()
    assert len(set(row["ports"].values())) == 4
    assert all(1024 <= p <= 65535 for p in row["ports"].values())
    assert 0 < row["ready"] < row["end"]
    bad = hashlib.sha256(b"no certificate\n").hexdigest()
    invalid = hashlib.sha256(invalid_config(row["ports"]).encode()).hexdigest()
    a, b = trust["a"], trust["b"]
    assert len({a, b, bad}) == 3
    ops = row["control"]
    assert [item["bundle"] for item in ops] == [bad, bad, b, a, a, a]
    assert [item["config"] for item in ops] == [row["config"]] * 4 + [invalid] * 2
    assert [(item["verb"], item["exit"], item["ca_error"]) for item in ops] == [
        ("check", 1, True),
        ("reload", 1, True),
        ("reload", 0, False),
        ("reload", 0, False),
        ("check", 1, True),
        ("reload", 1, True),
    ]
    assert [op["at"] for op in ops] == sorted(op["at"] for op in ops)
    req = row["sent"]
    receipts = row["received"]
    stages = row["snapshots"]
    assert [v["path"] for v in req] == PRE + RACE + [
        "/rotating/preserved",
        "/cancel/start",
        *SECOND,
        "/rotating/recovered",
        "/rotating/final",
    ]
    calls = {c["path"]: c for c in receipts if c["path"] != "/probe"}
    assert len(calls) == len(receipts) - 3
    r = {v["path"]: v for v in req}
    blocked = {"/rotating/reject", "/wrong/reject", "/publicroots/reject"}
    assert set(calls) == set(r) - blocked
    assert row["ready"] <= req[0]["start"]
    for item in receipts:
        peer = item["peer"]
        assert item["method"] == "GET" and item["version"] == "HTTP/1.1"
        assert item["correct_host"] and peer == expect_target(item["path"])
        assert item["probe"] == (item["path"] == "/probe")
        assert item["tls"] == (peer != "plain")
        if item["tls"]:
            assert item["alpn"] in (
                ["http/1.1", None] if item["path"] in WS else ["http/1.1"]
            )
        else:
            assert item["alpn"] is None
    for item in req:
        path = item["path"]
        assert item["start"] <= item["headers"] <= item["end"] <= row["end"]
        if path in blocked:
            assert item["code"] == 502
            continue
        observed = calls[path]
        assert item["start"] <= observed["at"] <= observed["reply"] <= item["headers"]
        assert item["code"] == (101 if path in WS else 200)
        if path in WS:
            assert item["headers"] <= observed["echo"] <= item["end"]
            body = b"\x81\x02hi"
        elif path == "/cancel/start":
            body = b"x"
        else:
            body = payload(observed["peer"], path)
        assert item["body"] == hashlib.sha256(body).hexdigest()
    assert calls["/secure/tls"]["resumed"] is False
    assert max(calls[k]["at"] for k in RACE) <= min(calls[k]["reply"] for k in RACE)
    held = r["/cancel/start"]
    assert (
        stages[0]["at"]
        < ops[0]["at"]
        <= ops[1]["at"]
        <= r["/rotating/preserved"]["start"]
    )
    assert (
        held["held"]
        <= ops[2]["at"]
        <= stages[1]["at"]
        <= held["end"]
        <= calls["/cancel/start"]["peer_closed"]
        <= r[SECOND[0]]["start"]
    )
    assert stages[2]["at"] <= ops[3]["at"] <= r["/rotating/recovered"]["start"]
    assert (
        stages[3]["at"] <= ops[4]["at"] <= ops[5]["at"] <= r["/rotating/final"]["start"]
    )
    assert [s["generation"] for s in stages] == [1, 2, 2, 3, 3]
    assert [s["reload_failure_total"] for s in stages] == [0, 1, 1, 1, 2]
    for i, s in enumerate(stages):
        assert (
            s["upstream_in_use"]
            == s["active_requests"]
            == s["retired_generations"]
            == int(i == 1)
        )
        assert s["generation"] == s["reload_success_total"] + 1 == s["probes_total"]
        assert (
            s["active_probes"]
            == s["upstream_waiting"]
            == s["probe_failures_total"]
            == s["retired_aborted_total"]
            == 0
        )
    probes = [v for v in receipts if v["path"] == "/probe"]
    assert len(probes) == 3
    for probe, lo, hi in zip(
        probes,
        [0, held["held"], stages[2]["at"]],
        [stages[i]["at"] for i in (0, 1, 3)],
        strict=True,
    ):
        assert lo <= probe["at"] <= probe["reply"] <= hi
    return {
        "ready": row["ready"],
        "first_http": req[0]["end"] - row["ready"],
        "probe": probes[0]["at"],
        "tls": req[1]["end"] - req[1]["start"],
        "ws": req[2]["end"] - req[2]["start"],
        "wss": req[3]["end"] - req[3]["start"],
        "parallel": max(r[k]["end"] for k in RACE) - min(r[k]["start"] for k in RACE),
    }


def suite(name, base, bins, tmp, deadline):
    if name in ("default", "lean"):
        cmd = [bins[name], "--nocapture"]
    else:
        cmd = [sys.executable, "-B", "tests/" + name + ".py"]
        if name == "tls":
            cmd.append("--h2")
        if name == "m21_edges":
            cmd.extend(["--output", str(tmp / "edges.json")])
        if name == "proxy":
            cmd = [
                "bwrap",
                "--unshare-net",
                "--bind",
                "/",
                "/",
                "--dev-bind",
                "/dev",
                "/dev",
                "--proc",
                "/proc",
                "--",
                *cmd,
            ]
    env = dict(
        os.environ,
        KUBIO=str(bins["B"]),
        KUBIO_LEAN=str(bins["lean_debug"]),
        TMPDIR=str(tmp),
        KUBIO_WORK=str(base),
        PYTHONDONTWRITEBYTECODE="1",
    )
    for key in ("PYTHONOPTIMIZE", "SSLKEYLOGFILE", "PYTHONPATH"):
        env.pop(key, None)

    def process(argv):
        with subprocess.Popen(
            argv,
            cwd=base,
            env=env,
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as p:
            try:
                out, err = p.communicate(timeout=deadline - time.monotonic())
            except BaseException:
                if p.poll() is None:
                    os.killpg(p.pid, signal.SIGKILL)
                    p.wait()
                raise
            return p.returncode, out, err

    start = uptick()
    if name == "m21_edges":
        assert process([*cmd, "--dry-run"])[0] == 0
    code, stdout, stderr = process(cmd)
    data = {
        "exit": code,
        "elapsed_us": uptick() - start,
        "markers": [m for m in REGRESS[name] if m.encode() in stdout],
        "stdout": hashlib.sha256(stdout).hexdigest(),
        "stderr": hashlib.sha256(stderr).hexdigest(),
    }
    if name == "m21_edges" and code == 0:
        edge = read(tmp / "edges.json")
        data["slots"] = [
            edge["status"][k]["upstream_in_use"]
            for k in ("full", "refused", "freed", "reacquired", "empty")
        ]
        data["refused"] = edge["responses"]["/slots"][0]
        data["post"] = [
            edge["commits"],
            sum(p[2] == "/write" for p in edge["received"]),
        ]
    return data


async def cold(folder, bins, result):
    for ca in ("a", "b"):
        d = folder / ca
        d.mkdir()
        openssl(d)
    result["roots"] = {ca: sha(folder / ca / "ca.pem") for ca in ("a", "b")}
    for arm in ARMS:
        row = {"arm": arm, "binary": sha(bins[arm])}
        result["trials"].append(row)
        await Trial(folder, bins[arm], row).run()
        audit_trial(row, result["roots"])


def analyze(seal, result):
    import copy

    assert result["complete"] and 0 < result["elapsed_s"] <= CAP
    assert (
        seal["sources"] == sources()
        and seal["expected"] == BOOK
        and seal["markers"] == REGRESS
    )
    assert seal["config_template"] == config({"front": 1, "plain": 2, "a": 3, "b": 4})
    assert seal["arms"] == ARMS == "".join(r["arm"] for r in result["trials"])
    assert seal["builds"]["K"] != seal["builds"]["B"]
    for row in result["trials"]:
        assert row["binary"] == seal["builds"][row["arm"]]
    samples = [audit_trial(row, result["roots"]) for row in result["trials"]]
    suites = result["suites"]
    assert set(suites) == set(REGRESS)
    for k, markers in REGRESS.items():
        assert (
            suites[k]["exit"] == 0
            and suites[k]["markers"] == markers
            and 0 < suites[k]["elapsed_us"] <= result["elapsed_s"] * 1e6
        )
    edges = suites["m21_edges"]
    assert (
        edges["slots"] == [128, 128, 127, 128, 0]
        and edges["refused"] == 503
        and edges["post"] == [1, 1]
    )
    mutations = []
    for kind, mutate in [
        (
            "ALPN",
            lambda r: next(
                i for i in r["received"] if i["path"] == "/secure/tls"
            ).update(alpn="h2"),
        ),
        ("old_generation", lambda r: r["snapshots"][1].update(retired_generations=0)),
        ("lost_receipt", lambda r: r["received"].pop()),
        ("ca_reuse", lambda r: r["control"][2].update(bundle=result["roots"]["a"])),
        (
            "wrong_target",
            lambda r: next(i for i in r["received"] if i["path"] == "/mixed/0").update(
                peer="a"
            ),
        ),
    ]:
        altered = copy.deepcopy(result["trials"][1])
        mutate(altered)
        try:
            audit_trial(altered, result["roots"])
        except AssertionError:
            mutations.append(kind)
        else:
            raise AssertionError(kind)
    details = {}
    for key in samples[0]:
        details[key] = {}
        for arm in "KB":
            numbers = [
                sample[key]
                for label, sample in zip(ARMS, samples, strict=True)
                if label == arm
            ]
            details[key][arm] = {"samples": numbers, "median": median(numbers)}
        pairs = list(
            zip(details[key]["K"]["samples"], details[key]["B"]["samples"], strict=True)
        )
        details[key]["slower"] = sum(b > k for k, b in pairs)
    return {
        "trials": len(samples),
        "suites": len(suites),
        "first_us": details,
        "refused_bad_ca": len(samples),
        "mutations": mutations,
        "checks_per_process": len(BOOK),
        "builds": seal["builds"],
    }


def verify(out):
    path = Path(out) / "contract.json"
    plan = path.with_suffix(".plan.json")
    result = read(path)
    assert result["seal_sha256"] == sha(plan)
    return analyze(read(plan), result)


def markdown(summary):
    labels = {
        "ready": "기동~TCP 연결",
        "first_http": "TCP 준비~첫 HTTP 본문",
        "probe": "기동~첫 점검 원점 수신",
        "tls": "새 TLS 원점 요청",
        "ws": "첫 WS 왕복",
        "wss": "첫 TLS WS 왕복",
        "parallel": "동시 첫 사용 8건",
    }
    text = [
        "원점 전송 계약은 KB·BK·BK·KB 순으로 매번 새 서버에서 확인했다. HTTP 클라이언트와 프록시 사이에는 루프백 평문 연결을 사용했다. TLS는 프록시와 원점 사이에서 새 연결로 협상했다. 기동은 프로세스 생성 직전부터 잰 값이다. 첫 점검은 기동과 겹친다. 시간에는 시험기의 예약과 처리도 포함된다.",
        "",
        "| 항목 (µs) | K 표본 | B 표본 | K 중앙값 | B 중앙값 | B 증가 쌍 |",
        "|---|---|---|---:|---:|---:|",
    ]
    for k, name in labels.items():
        d = summary["first_us"][k]
        a, b = d["K"], d["B"]
        text.append(
            f"| {name} | {', '.join(map(str, a['samples']))} | {', '.join(map(str, b['samples']))} | {a['median']:.1f} | {b['median']:.1f} | {d['slower']}/4 |"
        )
    text.extend(
        [
            "",
            "각 실행에서 혼합 풀의 HTTP·HTTPS 원점 수신과 WebSocket 에코를 대조했다. 두 풀에 각각 4개 요청이 모두 도착한 뒤 응답을 허용했다. 같은 경로의 CA를 바꾸자 기존 리프가 거절됐고 원래 CA를 다시 적용하자 성공했다. 잘못된 CA 및 평문 전용 풀의 CA 지정은 검사와 재로드에서 모두 거절됐다. 첫 전송 중 재로드한 뒤 취소하자 이전 세대와 허가가 정리됐다.",
            "",
            "B의 별도 회귀는 기본·HTTP/3 제외 통합 시험과 프록시, 파일, TLS·HTTP/2, HTTP/3, gRPC·h2c, 설정 교체, 장애 경계 등 9개다. 128개 허가를 보유한 채 129번째 요청은 503으로 거절됐고 한 슬롯을 반납하자 다시 획득했다. 응답 전에 끊긴 POST의 원점 수신은 한 번이었다.",
        ]
    )
    return "\n".join(text) + "\n"


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    if not __debug__:
        p.error("assertions required")
    start = time.monotonic()
    work = Path(os.environ["KUBIO_WORK"]).resolve()
    bins = layout(work)
    spec = plan(work, bins)
    out = args.output.resolve()
    plan_path = out.with_suffix(".plan.json")
    if out.exists():
        p.error("new output required")
    if args.dry_run:
        write(plan_path, spec)
        print(
            "M36 transport",
            len(ARMS),
            "cold starts +",
            len(REGRESS),
            "suites,",
            CAP,
            "s",
        )
        return
    assert read(plan_path) == spec, "missing dry-run or input drift"
    result = {
        "seal_sha256": sha(plan_path),
        "trials": [],
        "suites": {},
        "complete": False,
    }
    deadline = start + CAP - 1
    try:
        with tempfile.TemporaryDirectory(dir=work) as d:
            folder = Path(d)
            asyncio.run(asyncio.wait_for(cold(folder, bins, result), 12))
            with ThreadPoolExecutor(max_workers=len(REGRESS)) as pool:
                tasks = {
                    name: pool.submit(suite, name, work / "B", bins, folder, deadline)
                    for name in REGRESS
                }
                for name, future in tasks.items():
                    result["suites"][name] = future.result()
        result["complete"] = True
    except BaseException as e:
        result["failure"] = type(e).__name__
        raise
    finally:
        result["elapsed_s"] = time.monotonic() - start
        write(out, result)
    print(json.dumps(analyze(spec, result), sort_keys=True))


if __name__ == "__main__":
    main()
