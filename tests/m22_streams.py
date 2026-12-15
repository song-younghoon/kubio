"""Compare authenticated streams over verified loopback TLS, including a concurrent reload.

Use --b PATH --x PATH --output streams.json --dry-run, then omit --dry-run.
Use --audit streams.json offline. No network outside the private test servers.
"""

import argparse
import base64
import contextlib
import hashlib
import http.client
import http.server
import json
import os
import signal
import socket
import subprocess
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import tls

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "examples/m22/streams"
HOST, IP = "manual.test", "127.0.0.1"
PATHS = {"sse": "/events?channel=7", "ws": "/ws?channel=7", "grpc": "/kubio.Local/Echo"}
C_SHA = "a563843e11cbce39c557bd429ebb787d56f49d51d9bbb3292cd9b36b37a60cdf"
AUTH = "Basic " + base64.b64encode(b"reader:stream-fixture").decode()
BAD = "Basic " + base64.b64encode(b"reader:invalid-fixture").decode()
CAP = 9
ACCEPT = "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
UPGRADE = (
    "Connection: Upgrade\r\nUpgrade: websocket\r\n"
    "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
)


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def fields(items):
    return [
        [k.lower(), "<redacted>" if k.lower() in ("authorization", "cookie") else v]
        for k, v in items
    ]


def stamp():
    return time.monotonic_ns()


def rpc_blob(value):
    return b"\x00" + len(value).to_bytes(4, "big") + value


def frame(data, code=0x81):
    mask = os.urandom(4)
    return (
        bytes([code, 128 + len(data)])
        + mask
        + bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    )


def receive(stream):
    head = stream.read(2)
    if not head:
        return None
    require(len(head) == 2 and 128 <= head[1] <= 253, "masked short WS frame")
    key = stream.read(4)
    payload = stream.read(head[1] - 128)
    return head[0], bytes(b ^ key[i % 4] for i, b in enumerate(payload))


def message(kind, generation, part):
    return {
        "ws": f"{generation}:{part}",
        "sse": f"data: {generation}:{part}\n\n",
        "grpc": f"echo:{generation}:{part}",
    }[kind]


@contextlib.contextmanager
def origins(run):
    import grpc

    release = {name: threading.Event() for name in ("live", "reload")}
    cancelled = {kind: threading.Event() for kind in PATHS}

    def request(kind, method, path, headers):
        record = {
            "kind": kind,
            "method": method,
            "path": path,
            "headers": fields(headers),
            "received": [],
            "at": stamp(),
        }
        run["origin"].append(record)
        hdr = dict(record["headers"])
        return record, hdr["x-case"].split("-")[-1], hdr["x-generation"]

    def closed(kind, record):
        record["cancel_ns"] = stamp()
        cancelled[kind].set()

    class HTTP(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_GET(self):
            self.connection.settimeout(3)
            kind = "ws" if self.path.startswith("/ws") else "sse"
            row, mode, gen = request(
                kind, self.command, self.path, self.headers.items()
            )
            self.close_connection = True
            if kind == "ws":
                self.send_response(101)
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", ACCEPT)
                self.end_headers()
                while True:
                    result = receive(self.rfile)
                    if result is None:
                        if mode == "cancel":
                            closed(kind, row)
                        return
                    opcode, data = result
                    if opcode == 0x88:
                        self.wfile.write(b"\x88\x02\x03\xe8")
                        return
                    require(opcode == 0x81, "expected WS text")
                    row["received"].append(data.decode())
                    reply = message(kind, gen, data.decode()).encode()
                    self.wfile.write(bytes([0x81, len(reply)]) + reply)
            else:
                first, last = (message(kind, gen, p).encode() for p in ("one", "two"))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(first) + len(last)))
                self.end_headers()
                self.wfile.write(first)
                if mode == "cancel":
                    if self.rfile.read(1) == b"":
                        closed(kind, row)
                elif release[mode].wait(3):
                    self.wfile.write(last)

    def echo(requests, context):
        row, mode, gen = request(
            "grpc", "POST", PATHS["grpc"], context.invocation_metadata()
        )
        if mode == "cancel":
            context.add_callback(lambda: closed("grpc", row))
        context.send_initial_metadata((("origin", "loopback"),))
        for data in requests:
            row["received"].append(data.decode())
            yield message("grpc", gen, data.decode()).encode()
        context.set_trailing_metadata((("stream-result", "complete"),))

    with (
        http.server.ThreadingHTTPServer((IP, 0), HTTP) as web,
        ThreadPoolExecutor(max_workers=4) as pool,
    ):
        worker = threading.Thread(target=web.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        rpc = grpc.server(pool)
        rpc.add_generic_rpc_handlers(
            (
                grpc.method_handlers_generic_handler(
                    "kubio.Local", {"Echo": grpc.stream_stream_rpc_method_handler(echo)}
                ),
            )
        )
        port = rpc.add_insecure_port(f"{IP}:0")
        rpc.start()
        try:
            run["ports"].update(WEB=web.server_port, RPC=port)
            yield release, cancelled
        finally:
            for gate in release.values():
                gate.set()
            rpc.stop(0).wait(1)
            web.shutdown()
            worker.join(1)


def connect(stack, ca, port, alpn):
    sock = stack.enter_context(tls.tls(port, HOST, ca, alpn))
    require(sock.selected_alpn_protocol() == alpn, "ALPN")
    return sock


def deny_rpc(stack, ca, port, row):
    """Observe the actual 401 + challenge before gRPC maps it to UNAUTHENTICATED."""
    import h2.connection
    import h2.events

    sock = connect(stack, ca, port, "h2")
    h2c = h2.connection.H2Connection()
    h2c.initiate_connection()
    h2c.send_headers(
        1,
        [
            (":authority", HOST),
            (":path", PATHS["grpc"]),
            (":scheme", "https"),
            (":method", "POST"),
            ("te", "trailers"),
            ("content-type", "application/grpc"),
            ("authorization", BAD),
            ("x-case", "grpc-deny"),
        ],
    )
    h2c.send_data(1, rpc_blob(b"one"), end_stream=True)
    sock.sendall(h2c.data_to_send())
    body = bytearray()
    while True:
        data = sock.recv(65536)
        require(data, "response missing for denied RPC")
        for event in h2c.receive_data(data):
            if isinstance(event, h2.events.ResponseReceived):
                row["headers"] = fields(
                    (k.decode(), v.decode()) for k, v in event.headers
                )
                row["status"] = int(dict(row["headers"])[":status"])
                row["location"] = dict(row["headers"]).get("location")
            elif isinstance(event, h2.events.DataReceived):
                body.extend(event.data)
                require(len(body) < 4096, "unbounded error response")
            elif isinstance(event, h2.events.StreamEnded):
                row["body"] = body.decode()
                return


def open_stream(stack, ca, port, kind, mode, row, gate):
    """Return an explicit completion or abort callback after the first application frame."""
    import grpc

    key = f"{kind}-{mode}"
    row["start"] = stamp()
    token = AUTH if mode != "deny" else BAD
    if kind == "grpc":
        if mode == "deny":
            return deny_rpc(stack, ca, port, row)
        options = (
            ("grpc.ssl_target_name_override", HOST),
            ("grpc.enable_http_proxy", 0),
            ("grpc.enable_retries", 0),
            ("grpc.use_local_subchannel_pool", 1),
        )
        channel = stack.enter_context(
            grpc.secure_channel(
                f"{IP}:{port}", grpc.ssl_channel_credentials(ca.read_bytes()), options
            )
        )

        def requests():
            yield b"one"
            if gate.wait(3) and mode != "cancel":
                yield b"two"

        stack.callback(gate.set)
        call = channel.stream_stream(PATHS[kind])(
            requests(),
            timeout=4,
            metadata=(
                ("authorization", token),
                ("x-case", key),
                ("x-generation", "forged"),
            ),
        )
        row["first"] = next(call).decode()
        row["headers"] = fields(call.initial_metadata())

        def finish():
            if mode == "cancel":
                call.cancel()
                gate.set()
            else:
                row["rest"] = [x.decode() for x in call]
                row["trailers"] = fields(call.trailing_metadata())
            row["code"] = call.code().name

    else:
        sock = connect(stack, ca, port, "http/1.1")
        extra = UPGRADE if kind == "ws" else "Accept: text/event-stream\r\n"
        sock.sendall(
            (
                f"GET {PATHS[kind]} HTTP/1.1\r\nHost: {HOST}\r\nAuthorization: {token}\r\n"
                f"X-Case: {key}\r\nX-Generation: forged\r\n{extra}\r\n"
            ).encode()
        )
        response = stack.enter_context(http.client.HTTPResponse(sock))
        response.begin()
        row["status"] = response.status
        row["headers"] = fields(response.getheaders())
        row["location"] = response.getheader("Location")
        if mode == "deny":
            row["body"] = response.read(4096).decode()
            return
        if kind == "ws":
            # Wait to send the first frame until the 101 response is consumed.
            stream = stack.enter_context(sock.makefile("rb"))

            def echo(value):
                sock.sendall(frame(value))
                head = stream.read(2)
                require(len(head) == 2 and head[0] == 0x81 and head[1] < 126, "WS echo")
                return stream.read(head[1]).decode()

            row["first"] = echo(b"one")
        else:
            row["first"] = response.read(len(message(kind, "v1", "one"))).decode()

        def finish():
            if mode == "cancel":
                sock.shutdown(socket.SHUT_RDWR)
            elif kind == "ws":
                row["rest"] = [echo(b"two")]
                sock.sendall(frame(b"\x03\xe8", 0x88))
                row["close_frame"] = stream.read(4).hex()
            else:
                row["rest"] = [response.read(4096).decode()]

    row["first_ns"] = stamp()
    return finish


def exercise(run, ca, reload, release, cancelled):
    with contextlib.ExitStack() as stack:

        def wave(mode):
            pending = {}
            for kind in PATHS:
                key = f"{kind}-{mode}"
                row = run["clients"][key] = {}
                gate = release.get(mode, threading.Event())
                pending[kind] = open_stream(
                    stack, ca, run["ports"]["TLS"], kind, mode, row, gate
                )
            return pending

        def finish(mode, pending):
            run[mode + "_trigger"] = stamp()
            if mode in release:
                release[mode].set()
            for kind, complete in pending.items():
                complete()
                run["clients"][f"{kind}-{mode}"]["end"] = stamp()

        wave("deny")
        run["origin_after_deny"] = len(run["origin"])
        live = wave("live")
        finish("cancel", wave("cancel"))
        run["cancelled"] = {kind: event.wait(0.5) for kind, event in cancelled.items()}
        run["reload_started"] = stamp()
        reload()
        run["published"] = stamp()
        finish("reload", wave("reload"))
        finish("live", live)


def render(template, ports, version):
    text = template.read_text()
    for key, value in {**ports, "VERSION": version}.items():
        text = text.replace(f"@{key}@", str(value))
    return text


def launch(root, tag, binary, run):
    base = root / tag
    base.mkdir(mode=0o700)
    tls.openssl(base)
    ca = base / "ca.pem"
    run["ca_sha256"] = sha(ca)
    env = dict(
        os.environ,
        HOME=str(base),
        XDG_CONFIG_HOME=str(base / "cfg"),
        XDG_DATA_HOME=str(base / "data"),
        NO_PROXY="*",
        no_proxy="*",
    )
    caddy = tag == "C"
    config = base / ("Caddyfile" if caddy else "kubio.toml")
    template = SITE / (config.name + ".in")
    args = ["--config" if caddy else "-c", config.name]
    admin = ["--address", f"{IP}:{run['ports']['ADMIN']}"] if caddy else []

    def command(*params):
        return subprocess.run(
            [binary, *params],
            cwd=base,
            env=env,
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        ).stdout

    with origins(run) as (release, cancelled):
        for version in ("v1", "v2"):
            run["configs"][version] = render(template, run["ports"], version)
            config.write_text(run["configs"][version])
            if caddy:
                run["adapt_" + version] = json.loads(command("adapt", *args))
            command("validate" if caddy else "check", *args)
        config.write_text(run["configs"]["v1"])

        def reload():
            config.write_text(run["configs"]["v2"])
            run["reload"] = command("reload", *args, *admin)

        with (base / "server.log").open("wb") as log:
            child = subprocess.Popen(
                [binary, "run", *args], cwd=base, env=env, stdout=log, stderr=log
            )
            run["pid"] = child.pid
            try:

                def ready():
                    require(child.poll() is None, f"{tag} failed to start")
                    with tls.tls(run["ports"]["TLS"], HOST, ca) as sock:
                        return sock.version()

                run["tls"] = tls.wait_for(ready, 1)
                exercise(run, ca, reload, release, cancelled)
            finally:
                child.terminate()
                try:
                    run["exit"] = child.wait(timeout=0.8)
                except subprocess.TimeoutExpired:
                    child.kill()
                    run["exit"] = child.wait()
                raw = (base / "server.log").read_text()
                run["leaked"] = any(
                    x in raw for x in (AUTH, BAD, "stream-fixture", "invalid-fixture")
                )
                run["events"] = (
                    [
                        json.loads(line)
                        for line in raw.splitlines()
                        if line.startswith("{")
                    ]
                    if not run["leaked"]
                    else []
                )
                run["control_removed"] = not (base / ".kubio/kubio.toml.sock").exists()


def values(row, name):
    return [v for k, v in row["headers"] if k == name]


def check(run):
    counts = Counter(dict(row["headers"]).get("x-case") for row in run["origin"])
    expected = {f"{k}-{m}": 1 for k in PATHS for m in ("live", "cancel", "reload")}
    require(counts == expected, f"unexpected origin dispatch {counts}")
    require(
        run["exit"] == 0
        and not run["leaked"]
        and run["control_removed"]
        and run["tls"] in ("TLSv1.2", "TLSv1.3"),
        "cleanup, TLS or log protection",
    )
    require(
        run["cancel_trigger"]
        < run["reload_started"]
        < run["published"]
        < run["reload_trigger"]
        < run["live_trigger"],
        "incorrect order",
    )
    outcomes = {}
    for kind, path in PATHS.items():
        deny = run["clients"][f"{kind}-deny"]
        outcomes[f"stream-{kind}-deny"] = (
            run["origin_after_deny"] == 0
            and deny["status"] == 401
            and deny["location"] is None
            and deny["body"] == ""
            and values(deny, "www-authenticate") == ['Basic realm="kubio"']
        )
        for mode in ("live", "cancel", "reload"):
            key = f"{kind}-{mode}"
            (request,) = [r for r in run["origin"] if values(r, "x-case") == [key]]
            response = run["clients"][key]
            gen = "v2" if mode == "reload" else "v1"
            trigger = run[mode + "_trigger"]
            first = response["first_ns"]
            ok = (
                request["method"] == ("POST" if kind == "grpc" else "GET")
                and request["path"] == path
                and request["received"]
                == (
                    []
                    if kind == "sse"
                    else ["one"]
                    if mode == "cancel"
                    else ["one", "two"]
                )
                and values(request, "x-generation") == [gen]
                and values(request, "authorization") == []
                and values(request, "x-forwarded-proto") == ["https"]
                and values(request, "x-forwarded-for") == [IP]
                and response["start"]
                < request["at"]
                < first
                < trigger
                < response["end"]
                and response["first"] == message(kind, gen, "one")
            )
            if kind != "grpc":
                ok &= (
                    values(request, "host") == [f"{IP}:{run['ports']['WEB']}"]
                    and values(request, "x-forwarded-host") == [HOST]
                    and response["location"] is None
                )
                if kind == "ws":
                    ok &= (
                        response["status"] == 101
                        and values(response, "sec-websocket-accept") == [ACCEPT]
                        and [x.lower() for x in values(response, "upgrade")]
                        == ["websocket"]
                    )
                else:
                    ok &= response["status"] == 200 and values(
                        response, "content-type"
                    ) == ["text/event-stream"]
            else:
                ok &= values(response, "origin") == ["loopback"] and response[
                    "code"
                ] == ("CANCELLED" if mode == "cancel" else "OK")
            if mode == "cancel":
                ok &= (
                    run["cancelled"][kind]
                    and trigger < request.get("cancel_ns", 0) < run["reload_started"]
                )
            else:
                ok &= response["rest"] == [message(kind, gen, "two")]
                if kind == "ws":
                    ok &= response["close_frame"] == "880203e8"
                if kind == "grpc":
                    ok &= dict(response["trailers"])["stream-result"] == "complete"
                if mode == "live":
                    ok &= (
                        first < run["cancel_trigger"]
                        and response["end"] > run["published"]
                    )
                else:
                    ok &= run["published"] < response["start"]
            outcomes[f"stream-{key}"] = ok
        outcomes[f"stream-{kind}-reload"] &= outcomes[f"stream-{kind}-live"]
    return outcomes


def cases(report):
    matrix = {}
    require(set(report["runs"]) == set(report["plan"]["sha256"]), "arms")
    for arm, run in report["runs"].items():
        for case, passed in check(run).items():
            matrix.setdefault(case, {})[arm] = passed
    return matrix


def plan(files):
    return {
        "cap_s": CAP if "X" in files else 6,
        "estimate_s": {
            "startup_checks": 1,
            "warmup": 0,
            "interaction": 1,
            "cleanup": 1,
        },
        "sha256": {key: sha(path) for key, path in files.items()},
        "sources": {
            p.name: sha(p)
            for p in [Path(__file__), Path(tls.__file__), *sorted(SITE.glob("*.in"))]
        },
        "paths": PATHS,
        "expected": {
            "deny": "401, empty body, Basic realm kubio, no upstream",
            "live": "one before abort, two after new generation, one origin dispatch",
            "cancel": "first message then downstream abort, origin closure before reload",
            "reload": "new v2 while old v1 active, both finish independently",
            "headers": "strip Authorization, overwrite forged generation, verified forwarding, no Location",
            "grpc": "loopback metadata, echo frames, OK and complete trailers or CANCELLED",
            "ws": "101 and accept, bidirectional masked echoes with 1000 close for live and reload",
            "sse": "200 text/event-stream with separate events",
        },
        "not_compared": {
            "ports, TLS identity, timestamps, request ID": "fresh isolated listeners, certificates and requests",
            "server, date, via, framing, user-agent": "implementation and hop-specific metadata",
            "gRPC status line, authority": "grpcio exposes status code and application metadata, not these wire fields",
            "credentials": "disposable Basic input and secret values never recorded, presence at origin fails",
        },
    }


def execute(output, expected, files):
    start = time.monotonic()
    report = {"plan": expected, "runs": {}, "complete": False}

    def expired(*_):
        raise TimeoutError("stream campaign deadline")

    old = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, expected["cap_s"] - 1.5)
    try:
        with tempfile.TemporaryDirectory(
            dir=os.environ["KUBIO_WORK"], prefix="s."
        ) as tmp:
            ports = iter(tls.ports(9))
            for tag, binary in files.items():
                run = report["runs"][tag] = {
                    "ports": {k: next(ports) for k in ("HTTP", "TLS", "ADMIN")},
                    "configs": {},
                    "origin": [],
                    "clients": {},
                }
                launch(Path(tmp), tag, binary, run)
        report["cases"] = cases(report)
        report["complete"] = True
    except BaseException as error:
        report["error"] = type(error).__name__ + ": " + str(error)
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        report["elapsed_s"] = time.monotonic() - start
        with output.open("x") as f:
            json.dump(report, f, indent=2)
            f.write("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--audit", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--smoke", action="store_true", help="L1 B/C only")
    parser.add_argument("--b", type=Path)
    parser.add_argument("--x", type=Path)
    parser.add_argument("--caddy", type=Path, default=Path("/usr/bin/caddy"))
    args = parser.parse_args()
    output = args.output or args.audit
    seal = output.with_suffix(".plan.json")
    if args.output:
        require(
            args.b and (bool(args.x) != args.smoke) and not output.exists(),
            "fresh --output, --b and --x required",
        )
        files = {
            "B": args.b.resolve(),
            "C": args.caddy.resolve(),
        }
        if args.x:
            files["X"] = args.x.resolve()
        expected = plan(files)
        require(expected["sha256"]["C"] == C_SHA, "M20 Caddy SHA mismatch")
        if args.dry_run:
            with seal.open("x") as f:
                json.dump(expected, f, indent=2)
                f.write("\n")
            print(seal.read_text())
            return
        require(
            json.loads(seal.read_text()) == expected,
            "run --dry-run with identical inputs",
        )
        execute(output, expected, files)
    report = json.loads(output.read_text())
    require(
        report["complete"]
        and report["plan"] == json.loads(seal.read_text())
        and report["plan"]["sha256"]["C"] == C_SHA
        and set(report["runs"]) in ({"B", "C"}, {"B", "C", "X"})
        and 0 < report["elapsed_s"] < report["plan"]["cap_s"] <= CAP,
        "incomplete evidence, identity or budget",
    )
    matrix = cases(report)
    require(report["cases"] == matrix, "changed case results")
    failures = [
        (case, tag)
        for case, arms in matrix.items()
        for tag, ok in arms.items()
        if not ok
    ]
    require(not failures, f"stream contract failures {failures}")
    print(
        f"streams {list(report['runs'])}, {len(matrix)} cases, {report['elapsed_s']:.3f}s"
    )


if __name__ == "__main__":
    main()
