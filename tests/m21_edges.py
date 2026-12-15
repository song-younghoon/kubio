"""Real H1 origins, gated partial responses and control-plane races on private loopback."""

import argparse
import asyncio
import errno
import hashlib
import json
import os
import socket
import ssl
import tempfile
import time
from contextlib import AsyncExitStack
from pathlib import Path

from core import BIN, cli

from tls import openssl, ports

IP = "127.0.0.1"
PLAN = {
    "preparation": "block FIFO until starting visible, then publish TLS + HTTP",
    "write": "commit exactly one POST then close, expect 502, no retries",
    "headers": "two slow origins, one 170ms budget, 110ms per try, 504 within 270ms",
    "body": "prefix then abort or idle, no new attempts, then fresh response",
    "status": "origin 507 once, next request uses another target",
    "capacity": "128 held, 129 rejected, release 1, reacquire, drain to zero",
    "reload": "invalid cert, partial bind, shutdown while FIFO parse pending",
    "cleanup": "no outstanding client, held permits, background probes or listeners",
    "cap_s": 15,
}


def config(http, https, a, b):
    text = f"""[server]
http_listen="127.0.0.1:{http}"
https_listen="127.0.0.1:{https}"
access_log=true
[server.limits]
grace_s=1
"""
    groups = {"write": [a, b], "slow": [a, b], "direct": [a, b], "body": [a], "slots": [b]}
    for name, targets in groups.items():
        text += f"""
[upstream.{name}]
targets={json.dumps([f"http://127.0.0.1:{p}" for p in targets])}
retries=1
"""
        if name == "slow":
            text += "header_timeout_ms=110\nretry_budget_ms=170\n"
        if name == "body":
            text += "idle_timeout_ms=180\n"
    text += """
[[site]]
host="manual.test"
tls={ cert="leaf.pem", key="leaf.key" }
[[site.route]]
respond={status=200,body="secure"}
[[site]]
host="localhost"
tls="off"
"""
    for name in groups:
        text += f"""
[[site.route]]
path_prefix="/{name}"
upstream="{name}"
"""
    return text


async def feed(path):
    # Successful nonblocking open proves there is a reader in config::load.
    while True:
        try:
            return os.fdopen(os.open(path, os.O_WRONLY | os.O_NONBLOCK), "wb")
        except OSError as e:
            if e.errno != errno.ENXIO:
                raise
            await asyncio.sleep(0.002)


async def exercise(root, out, stack):
    address, secure, free = ports(3)
    file = root / "server.toml"
    openssl(root)
    events = {}

    def gate(path):
        return events.setdefault(path, asyncio.Event())

    received = out["received"] = []

    async def origin(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            method, path, _ = head.split(b"\r\n", 1)[0].decode().split()
            label = writer.get_extra_info("sockname")[1]
            received.append([label, method, path])
            if path == "/write":
                if await reader.readexactly(4) == b"once":
                    out["commits"] += 1
                return
            if path == "/slow":
                await reader.read()
                return
            code = 507 if path == "/direct/fail" else 200
            writer.write(f"HTTP/1.1 {code} test\r\nContent-Length: 2\r\nConnection: close\r\n\r\nx".encode())
            await writer.drain()
            if path == "/body/idle":
                await reader.read()
                return
            if path == "/body/cut" or path.startswith("/slots/"):
                await gate(path).wait()
                if path == "/body/cut":
                    return
            writer.write(b"y")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    out["commits"] = 0
    upstreams = [
        await stack.enter_async_context(await asyncio.start_server(origin, IP, 0, backlog=256))
        for _ in range(2)
    ]
    a, b = [s.sockets[0].getsockname()[1] for s in upstreams]
    out["config"] = text = config(address, secure, a, b)
    os.mkfifo(file, 0o600)
    log = stack.enter_context((root / "server.log").open("wb"))
    proc = await asyncio.create_subprocess_exec(BIN, "run", "-c", file, stderr=log)

    async def reap():
        if proc.returncode is None:
            proc.kill()
        await proc.wait()

    stack.push_async_callback(reap)
    out["pid"] = proc.pid

    def snap(label):
        v = json.loads(cli(file, "status"))
        out.setdefault("status", {})[label] = v
        return v

    with await feed(file) as writer:
        assert snap("starting")["state"] == "starting"
        writer.write(text.encode())
    file.unlink()
    file.write_text(text)
    while snap("ready")["generation"] == 0:
        await asyncio.sleep(0.003)

    async def request(path, expected=200):
        r, w = await asyncio.open_connection(IP, address)
        stack.callback(w.close)
        method = "POST" if path == "/write" else "GET"
        payload = "Content-Length: 4\r\n\r\nonce" if method == "POST" else "\r\n"
        w.write(f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n{payload}".encode())
        lines = (await r.readuntil(b"\r\n\r\n")).lower().decode().split("\r\n")
        code = int(lines[0].split()[1])
        rid = int(next(l.split(":")[1] for l in lines if l.startswith("x-request-id:")))
        out.setdefault("responses", {})[path] = [code, rid]
        assert code == expected, (path, code, expected)
        if path.startswith("/slots/") or path in ("/body/idle", "/body/cut"):
            assert await r.readexactly(1) == b"x"
            return r
        data = await r.read()
        if code == 200:
            assert data == b"xy"
        return None

    await request("/write", 502)
    assert snap("committed")["retries_total"] == 0
    t = time.monotonic()
    await request("/slow", 504)
    out["deadline_ms"] = (time.monotonic() - t) * 1000
    await request("/direct/fail", 507)
    await request("/direct/next")
    for path in ("/body/cut", "/body/idle"):
        reader = await request(path)
        gate(path).set()
        assert not await reader.read()
    await request("/body/new")
    state = snap("body")
    assert state["aborted"] == 2 and state["active_requests"] == 0
    held = await asyncio.gather(*(request(f"/slots/{n}") for n in range(128)))
    snap("full")
    await request("/slots", 503)
    snap("refused")

    async def release(n):
        gate(f"/slots/{n}").set()
        assert await held[n].read() == b"y"

    await release(0)
    snap("freed")
    held.append(await request("/slots/128"))
    snap("reacquired")
    await asyncio.gather(*(release(n) for n in range(1, 129)))
    snap("empty")
    ctx = ssl.create_default_context(cafile=str(root / "ca.pem"))

    def certificate():
        with (
            socket.create_connection((IP, secure), timeout=1) as conn,
            ctx.wrap_socket(conn, server_hostname="manual.test") as session,
        ):
            out.setdefault("certs", []).append(
                hashlib.sha256(session.getpeercert(binary_form=True)).hexdigest()
            )
            session.sendall(b"GET / HTTP/1.1\r\nHost: manual.test\r\nConnection: close\r\n\r\n")
            with session.makefile("rb") as stream:
                assert stream.read().endswith(b"secure")

    certificate()
    with socket.socket() as taken:
        taken.bind((IP, 0))
        for name, invalid in (
            ("cert", text.replace("leaf.key", "ca.key")),
            ("bind", text.replace(f':{secure}"', f':{taken.getsockname()[1]}"')),
        ):
            file.write_text(invalid.replace(f':{address}"', f':{free}"'))
            error = cli(file, "reload", False)
            if name == "bind":
                assert b"bind" in error
            with socket.socket() as spare:
                spare.bind((IP, free))
            certificate()
            assert snap(name)["generation"] == 1

    last = await request("/slots/129")
    file.unlink()
    os.mkfifo(file, 0o600)
    pending = await asyncio.create_subprocess_exec(BIN, "reload", "-c", file, stderr=asyncio.subprocess.PIPE)
    try:
        with await feed(file) as writer:
            snap("reading")
            assert b"draining" in cli(file, "stop")
            assert snap("stopping")["ready"] == 0
            writer.write(text.encode())
            _, err = await pending.communicate()
            assert pending.returncode and b"draining" in err
            assert b"draining" in cli(file, "reload", False)
            snap("denied")
    finally:
        if pending.returncode is None:
            pending.kill()
            await pending.wait()
    gate("/slots/129").set()
    assert await last.read() == b"y"
    out["exit"] = await proc.wait()
    assert not (root / ".kubio/server.toml.sock").exists()


def check(out):
    states = out["status"]
    assert out["exit"] == 0 and len(set(out["certs"])) == 1 and len(out["certs"]) == 3
    assert [
        states[name]["upstream_in_use"] for name in ("full", "refused", "freed", "reacquired", "empty")
    ] == [128, 128, 127, 128, 0]
    assert [states[name]["generation"] for name in ("cert", "bind", "reading", "stopping", "denied")] == [1] * 5
    assert states["denied"]["reload_failure_total"] == 4
    assert 145 <= out["deadline_ms"] <= 270
    received = out["received"]
    assert out["commits"] == sum(v[2] == "/write" for v in received) == 1
    assert len({v[0] for v in received if v[2] == "/slow"}) == 2
    assert len({v[0] for v in received if v[2].startswith("/direct")}) == 2
    assert not any(v[2] == "/slots" for v in received)
    last = states["empty"]
    assert last["completed_total"] == last["requests_total"] == 137, last
    assert last["healthy_targets"] == 5 and last["upstream_waiting"] == last["active_requests"] == 0
    assert last["attempts_total"] == len(received) - 1 and last["retries_total"] == 1
    for name in ("limit", "header_timeout", "retry_budget", "body_timeout", "body_error", "5xx", "transport"):
        assert last[f"upstream_{name}_total"] == 1, name
    logs = {r["request_id"]: r for r in out["logs"] if r["event"] == "access"}
    for path, reason in (
        ("/write", "transport"),
        ("/slow", "retry_budget"),
        ("/body/idle", "body_timeout"),
        ("/body/cut", "body_error"),
        ("/direct/fail", "5xx"),
        ("/slots", "limit"),
    ):
        row = logs[out["responses"][path][1]]
        assert row["failure"] == f"upstream_{reason}" and row["retries"] == int(path == "/slow"), row
    final = out["logs"][-1]
    assert final["event"] == "shutdown" and final["completed"] == 1 and final["pending"] == final["tasks"] == 0
    assert final["completed_total"] == final["requests_total"] == len(logs)
    print(
        "POST once, dual deadline, origin and body failures, 128 slots, TLS rollback, shutdown race OK",
        out["deadline_ms"],
    )


async def run(out):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        try:
            async with AsyncExitStack() as stack:
                await exercise(root, out, stack)
        finally:
            if (log := root / "server.log").exists():
                out["logs"] = [json.loads(line) for line in log.read_text().splitlines()]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.dry_run:
        args.output.with_suffix(".plan.json").open("x").write(json.dumps(PLAN, indent=2))
    elif args.check:
        check(json.loads(args.output.read_bytes()))
    else:
        assert json.loads(args.output.with_suffix(".plan.json").read_bytes()) == PLAN
        result = {"plan": PLAN}
        with args.output.open("x") as output:
            try:
                asyncio.run(asyncio.wait_for(run(result), 10))
                check(result)
            finally:
                json.dump(result, output, separators=(",", ":"))
