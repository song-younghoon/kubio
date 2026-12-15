"""Drain paired real gRPC, WebSocket and HTTP/3 SSE streams on one process.

PYTHONPATH=bench KUBIO=/.../kubio-B python3 -B tests/m21_drain.py --output drain.json --dry-run
Repeat without --dry-run for loopback testing. Replay offline with --audit drain.json.
"""

import argparse
import asyncio
import contextlib
import http.client
import http.server
import json
import signal
import socket
import ssl
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from experiment import checkpoint, digest
from m8 import PROXY, expire, work
from m8_report import require
from m8_server import HOST, IP, process
from m12 import status

import tls

LIMIT = 15
GRACE = 1
KINDS = ("grpc", "http2", "websocket", "http3", "sse")
FIRST, LAST = b"data: begin\n\n", b"data: end\n\n"


def plan():
    return {
        "sha256": digest(tls.SERVER),
        "inputs": {
            name: digest(Path(__file__).with_name(name))
            for name in (
                "m21_drain.py",
                "proxy.py",
                "proxy_grpc.py",
                "tls.py",
                "http3.py",
            )
        },
        "budget_s": LIMIT,
        "grace_s": GRACE,
        "estimate_s": 3,
        "steps": [
            "open two WebSockets, two gRPC streams over TLS h2, two SSE streams over TLS h3",
            "verify first messages and all six origin permits, send SIGTERM",
            "observe draining and no readiness, verify bidirectional WebSocket traffic",
            "finish one of each, hold the other until grace expiry",
            "check failure, disconnect and shutdown counts for each protocol",
        ],
        "expected_per_kind": {
            k: {"completed": 1, "forced": 1, "pending": 0} for k in KINDS
        },
        "exit_interval_s": [GRACE - 0.05, GRACE + 0.7],
    }


def configure(plain, secure, web, rpc):
    return f'''[server]
http_listen = "{IP}:{plain}"
https_listen = "{IP}:{secure}"
http3 = true
access_log = true
[server.limits]
grace_s = {GRACE}
[upstream.web]
targets = ["http://{IP}:{web}"]
retries = 0
[upstream.grpc]
targets = ["h2c://{IP}:{rpc}"]
retries = 0
[[site]]
host = "{HOST}"
tls = {{cert="leaf.pem",key="leaf.key"}}
http_exceptions = ["/ws"]
[[site.route]]
path = "/kubio.Local/Echo"
upstream = "grpc"
[[site.route]]
upstream = "web"
'''


@contextlib.contextmanager
def origins(release, closed):
    import grpc
    import proxy_grpc

    import proxy

    class Backend(proxy.Backend):
        def do_GET(self):
            if self.path == "/ws":
                return super().do_GET()
            self.send_response(200)
            self.send_header("Content-Length", str(len(FIRST) + len(LAST)))
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(FIRST)
            if self.path == "/short":
                if release.wait(6):
                    self.wfile.write(LAST)
            else:
                self.close_connection = True
                self.connection.settimeout(6)
                if self.rfile.read(1) == b"":
                    closed["sse"].set()

    def serve(requests, context):
        def gated():
            for request in requests:
                yield request
                if request == b"short":
                    if release.wait(6):
                        yield b"end"
                else:
                    context.add_callback(closed["grpc"].set)
                    closed["grpc"].wait(6)

        yield from proxy_grpc.echo(gated(), context)

    with (
        http.server.ThreadingHTTPServer((IP, 0), Backend) as web,
        ThreadPoolExecutor(max_workers=3) as pool,
    ):
        worker = threading.Thread(target=web.serve_forever, args=(0.025,), daemon=True)
        worker.start()
        rpc = grpc.server(pool)
        rpc.add_generic_rpc_handlers(
            (
                grpc.method_handlers_generic_handler(
                    "kubio.Local",
                    {"Echo": grpc.stream_stream_rpc_method_handler(serve)},
                ),
            )
        )
        port = rpc.add_insecure_port(f"{IP}:0")
        rpc.start()
        try:
            yield web.server_port, port
        finally:
            release.set()
            rpc.stop(0).wait(1)
            web.shutdown()
            worker.join(1)


def websocket(stack, port):
    sock = stack.enter_context(socket.create_connection((IP, port), timeout=3))
    stream = stack.enter_context(sock.makefile("rb"))
    sock.sendall(
        f"GET /ws HTTP/1.1\r\nHost: {HOST}\r\n".encode()
        + b"Connection: Upgrade\r\nUpgrade: websocket\r\n"
        b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n"
    )
    require(
        stream.readline().startswith(b"HTTP/1.1 101 ")
        and http.client.parse_headers(stream)["Sec-WebSocket-Accept"]
        == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        "WebSocket upgrade",
    )

    def echo():
        sock.sendall(b"\x81\x82\x01\x02\x03\x04ik")
        require(stream.read(4) == b"\x81\x02hi", "tunnel echo")

    echo()
    return sock, stream, echo


def grpc_pair(stack, port, cert):
    import grpc

    options = (
        ("grpc.ssl_target_name_override", HOST),
        ("grpc.enable_http_proxy", 0),
        ("grpc.enable_retries", 0),
    )
    channel = stack.enter_context(
        grpc.secure_channel(f"{IP}:{port}", grpc.ssl_channel_credentials(cert), options)
    )
    calls = []
    for name in (b"short", b"held"):
        call = channel.stream_stream("/kubio.Local/Echo")(iter([name]), timeout=7)
        require(
            next(call) == b"echo:" + name
            and dict(call.initial_metadata())["origin"] == "loopback",
            "gRPC prefix",
        )
        calls.append(call)
    return calls


async def until(predicate):
    while not predicate():
        await asyncio.sleep(0.003)


async def exercise(base, child, plain, secure, release, closed, result):
    import http3
    from aioquic.asyncio import connect
    from aioquic.quic.configuration import QuicConfiguration
    from aioquic.quic.events import ConnectionTerminated, StreamReset

    class Client(http3.Client):
        def quic_event_received(self, event):
            if isinstance(event, (ConnectionTerminated, StreamReset)):
                result.setdefault("quic_events", []).append(
                    [type(event).__name__, event.error_code]
                )
            super().quic_event_received(event)

        def open(self, path):
            i = self._quic.get_next_available_stream_id()
            self.replies[i] = ({}, bytearray(), asyncio.Event())
            self.h3.send_headers(
                i,
                [
                    (b":method", b"GET"),
                    (b":authority", HOST.encode()),
                    (b":scheme", b"https"),
                    (b":path", path),
                ],
                end_stream=True,
            )
            self.transmit()
            return self.replies[i]

    def snapshot(key, ready):
        require(child.poll() is None, "unexpected early process exit")
        if not (base / ".kubio/kubio.toml.sock").is_socket():
            return False
        result[key] = s = status(base)
        return ready(s)

    await until(lambda: snapshot("ready", lambda s: s["state"] == "ready"))
    cert = base / "ca.pem"
    config = QuicConfiguration(
        is_client=True,
        alpn_protocols=["h3"],
        server_name=HOST,
        cafile=str(cert),
        verify_mode=ssl.CERT_REQUIRED,
        idle_timeout=3,
    )
    with contextlib.ExitStack() as stack:
        grpc_short, grpc_held = grpc_pair(stack, secure, cert.read_bytes())
        ws_short, ws_held = (websocket(stack, plain) for _ in range(2))
        async with connect(
            IP, secure, configuration=config, create_protocol=Client
        ) as client:
            short, held = client.open(b"/short"), client.open(b"/held")
            await until(
                lambda: all(
                    data == FIRST and head.get(b":status") == b"200"
                    for head, data, _ in (short, held)
                )
            )
            result["alpn"] = client.alpn
            await until(lambda: snapshot("before", lambda s: s["upstream_in_use"] == 6))
            start = time.monotonic()
            child.terminate()
            await until(lambda: snapshot("draining", lambda s: s["draining"]))
            result["draining_s"] = time.monotonic() - start
            ws_short[2]()
            ws_held[2]()
            result["tunnel_echo_during_drain"] = True
            # This fixture finishes a tunnel by TCP half-close. Kubio relays bytes.
            ws_short[0].shutdown(socket.SHUT_WR)
            require(ws_short[1].read(1) == b"", "short WebSocket EOF")
            release.set()
            await short[2].wait()
            require(short[1] == FIRST + LAST, "finite h3 body")
            require(
                list(grpc_short) == [b"echo:end"]
                and dict(grpc_short.trailing_metadata())["stream-result"] == "complete",
                "finite gRPC trailers",
            )
            result["grpc_short"] = grpc_short.code().name
            await until(
                lambda: snapshot(
                    "held",
                    lambda s: (
                        s["upstream_in_use"] == 3
                        and all(s["active_" + k] == 1 for k in KINDS)
                    ),
                )
            )
            result["finite_s"] = time.monotonic() - start
            require(
                await asyncio.to_thread(ws_held[1].read, 1) == b"",
                "forced WebSocket EOF",
            )
            result["tunnel_eof_s"] = time.monotonic() - start
            await until(lambda: child.poll() is not None)
            result["exit_s"] = time.monotonic() - start
            result["exit"] = child.returncode
            await until(
                lambda: grpc_held.done() and all(e.is_set() for e in closed.values())
            )
            result["origin_closed"] = {k: e.is_set() for k, e in closed.items()}
            result["grpc_held"] = grpc_held.code().name
            result["h3_held_partial"] = held[1] == FIRST and not held[2].is_set()
            result["h3_finite"] = short[2].is_set() and short[1] == FIRST + LAST


async def run(result):
    release = threading.Event()
    closed = {k: threading.Event() for k in ("grpc", "sse")}
    with tempfile.TemporaryDirectory(dir=work(), prefix="drain21.") as folder:
        base = Path(folder)
        tls.openssl(base)
        result["ca_sha256"] = digest(base / "ca.pem")
        with origins(release, closed) as upstreams:
            plain, secure = tls.ports(2)
            file = base / "kubio.toml"
            result["config"] = configure(plain, secure, *upstreams)
            file.write_text(result["config"])
            try:
                with process(
                    [tls.SERVER, "run", "-c", file], base, PROXY, False
                ) as child:
                    result["pid"] = child.pid
                    await exercise(base, child, plain, secure, release, closed, result)
            finally:
                log = (base / "server.log").read_text()
                result["events"] = [
                    json.loads(line)
                    for line in log.splitlines()
                    if line.startswith("{")
                ]
                result["control_removed"] = not (
                    base / ".kubio/kubio.toml.sock"
                ).exists()


def validate(result):
    before, draining, held = (result[k] for k in ("before", "draining", "held"))
    require(
        result["exit"] == 0 and result["control_removed"] and result["alpn"] == "h3",
        "cleanup or ALPN",
    )
    require(
        before["ready"]
        and before["upstream_in_use"] == 6
        and before["active_requests"] == 4
        and all(before["active_" + k] == 2 for k in KINDS),
        "incorrect live occupancy",
    )
    require(
        draining["state"] == "draining"
        and not draining["ready"]
        and held["draining"]
        and all(held["active_" + k] == 1 for k in KINDS)
        and held["upstream_in_use"] == 3,
        "setup or drain state",
    )
    require(
        result["tunnel_echo_during_drain"]
        and result["h3_finite"]
        and result["h3_held_partial"]
        and result["grpc_short"] == "OK"
        and result["grpc_held"] not in ("OK", "DEADLINE_EXCEEDED")
        and result["origin_closed"] == {"grpc": True, "sse": True},
        "client or origin outcome",
    )
    require(
        0 <= result["draining_s"] <= result["finite_s"] < GRACE
        and GRACE - 0.05 <= result["tunnel_eof_s"] <= result["exit_s"] <= GRACE + 0.7,
        "common grace deadline",
    )
    (shutdown,) = [e for e in result["events"] if e["event"] == "shutdown"]
    require(
        shutdown["streams"] == result["plan"]["expected_per_kind"]
        and shutdown["requests_total"] == shutdown["completed_total"] == 6
        and shutdown["forced"] == shutdown["completed"] == 2
        and shutdown["pending"] == shutdown["log_dropped_total"] == 0,
        "shutdown ledger",
    )
    records = [r for r in result["events"] if r["event"] == "access"]
    require(
        Counter(r["outcome"] for r in records)
        == {"forced": 2, "response": 2, "upgrade": 2}
        and {r["request_id"] for r in records} == set(range(1, 7)),
        "access log reconciliation",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--audit", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    path = args.output or args.audit
    seal = path.with_suffix(".plan.json")
    if args.audit:
        result = json.loads(path.read_text())
        require(
            result["plan"] == json.loads(seal.read_text()) and result["complete"],
            "plan or partial run",
        )
        validate(result)
    else:
        start = time.monotonic()
        require(not path.exists(), "fresh output required")
        expected = plan()
        if args.dry_run:
            require(not seal.exists(), "plan exists")
            checkpoint(seal, expected)
            print(json.dumps(expected, indent=2))
            return
        require(
            json.loads(seal.read_text()) == expected, "changed inputs since dry-run"
        )
        result = {"plan": expected, "complete": False}
        old = signal.signal(signal.SIGALRM, expire)
        signal.setitimer(signal.ITIMER_REAL, LIMIT - 2 - (time.monotonic() - start))
        try:
            asyncio.run(asyncio.wait_for(run(result), 10))
            validate(result)
            result["complete"] = True
        except BaseException as exc:
            result["error"] = repr(exc)
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)
            result["elapsed_s"] = time.monotonic() - start
            result["remaining_pid"] = (
                "pid" in result and Path(f"/proc/{result['pid']}").exists()
            )
            checkpoint(path, result)
    require(
        0 < result["elapsed_s"] <= LIMIT and not result["remaining_pid"],
        "budget or lingering process",
    )
    print("SIGTERM drain OK", result["elapsed_s"])


if __name__ == "__main__":
    main()
