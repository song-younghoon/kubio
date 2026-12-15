"""Bounded Linux loopback connection, stream, and HTTPS cost comparison."""
import argparse
from scope import legacy, guard
import contextlib
import http.client as http_client
import json
import math
import os
from pathlib import Path
import platform
import re
import resource
import socket
import ssl
import statistics
import subprocess
import sys
import tempfile
import time

import h2.connection
import h2.events

from run import EXE_SHA, TYPE, capture, process, sha

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from tls import openssl, ports

IP = "127.0.0.1"
HOST = "manual.test"
STEPS = (32, 128, 512)
PER_H2_SOCKET = 32
MAX_RSS_KIB = 256 * 1024
OK = b"ok"
RESPONSE = (b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n"
            b"Content-Length: 2\r\nConnection: close\r\n\r\nok")
CLOCK = time.perf_counter
P256 = False


def config(server, http, https, upstream, *, capacity=False, slots=None, max_in_flight=1024):
    legacy("kubio" if server == "kubio_lean" else server)
    if server == "caddy":
        proxy = (f"@origin path /hold /api\n    reverse_proxy @origin {IP}:{upstream}"
                 if capacity else f"reverse_proxy /hold {IP}:{upstream}")
        return "Caddyfile", f"""{{
    admin off
    auto_https off
    persist_config off
    servers {{
        protocols h1 h2
        timeouts {{
            read_header 600s
            idle 600s
        }}
    }}
}}
http://{HOST}:{http} {{
    bind {IP}
    respond /probe "ok" 200
    {proxy}
}}
https://{HOST}:{https} {{
    bind {IP}
    tls leaf.pem leaf.key
    respond /probe "ok" 200
    {proxy}
}}
"""
    limits = f"connections = {slots}\nrequests = {slots}\n" if slots else ""
    api = ', "/api"' if capacity else ""
    route = '[[site.route]]\npath = "/api"\nupstream = "test"\n' if capacity else ""
    return "kubio.toml", f"""[server]
http_listen = "{IP}:{http}"
https_listen = "{IP}:{https}"
[server.limits]
{limits}header_timeout_s = 600
body_idle_s = 600
[upstream.test]
targets = ["http://{IP}:{upstream}"]
max_in_flight = {max_in_flight}
header_timeout_ms = 600000
[[site]]
host = "{HOST}"
http_exceptions = ["/probe", "/hold"{api}]
tls = {{ cert = "leaf.pem", key = "leaf.key" }}
[[site.route]]
path = "/probe"
respond = {{ status = 200, body = "ok" }}
[[site.route]]
path = "/hold"
upstream = "test"
{route}"""


def context(folder, protocol):
    ctx = ssl.create_default_context(cafile=str(folder / "ca.pem"))
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.set_alpn_protocols([protocol])
    if P256:
        ctx.set_ecdh_curve("prime256v1")
    return ctx


def connect(port, ctx=None, protocol="http/1.1"):
    client = http_client.HTTPConnection(IP, port, timeout=3)
    client.auto_open = 0  # A dead keep-alive connection must fail, never reconnect.
    try:
        client.connect()
        if ctx is not None:
            client.sock = ctx.wrap_socket(client.sock, server_hostname=HOST)
            assert client.sock.selected_alpn_protocol() == protocol
            assert client.sock.version() == "TLSv1.3" and not client.sock.session_reused
        return client
    except BaseException:
        client.close()
        raise


def get(client, path="/probe"):
    client.request("GET", path, headers={"Host": HOST})


def verify(client):
    response = client.getresponse()
    assert response.version == 11 and response.status == 200
    assert response.getheader("Content-Type") == TYPE
    assert response.getheader("Content-Length") == "2"
    assert response.read(3) == OK


def probe(client):
    get(client)
    verify(client)


class Multiplex:
    def __init__(self, sock, count=PER_H2_SOCKET):
        self.sock = sock
        self.h2 = h2.connection.H2Connection()
        self.h2.initiate_connection()
        self.pending = {}
        for _ in range(count):
            stream = self.h2.get_next_available_stream_id()
            self.h2.send_headers(stream, [
                (":method", "GET"), (":scheme", "https"), (":authority", HOST), (":path", "/hold")
            ], end_stream=True)
            self.pending[stream] = [None, b""]
        self.sock.sendall(self.h2.data_to_send())

    def finish(self):
        while self.pending:
            data = self.sock.recv(65536)
            assert data, "h2 connection lost"
            for event in self.h2.receive_data(data):
                if isinstance(event, h2.events.ResponseReceived):
                    self.pending[event.stream_id][0] = dict(event.headers)
                elif isinstance(event, h2.events.DataReceived):
                    self.pending[event.stream_id][1] += event.data
                    self.h2.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                elif isinstance(event, h2.events.StreamEnded):
                    headers, body = self.pending.pop(event.stream_id)
                    assert headers[b":status"] == b"200" and body == OK
                    assert headers[b"content-type"] == TYPE.encode()
                    assert headers[b"content-length"] == b"2"
                elif isinstance(event, (h2.events.StreamReset, h2.events.ConnectionTerminated)):
                    raise RuntimeError(event)
            self.sock.sendall(self.h2.data_to_send())


def rss(pid):
    pages = int(Path(f"/proc/{pid}/statm").read_text().split()[1])
    return pages * os.sysconf("SC_PAGE_SIZE") // 1024


def cpu(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().split()
    return (int(fields[13]) + int(fields[14])) / os.sysconf("SC_CLK_TCK")


def check(pid):
    if rss(pid) > MAX_RSS_KIB or rss(os.getpid()) > MAX_RSS_KIB * 2:
        raise RuntimeError("RSS ceiling exceeded")
    if CLOCK() > STOP:
        raise TimeoutError("benchmark deadline exceeded")


def socket_info(port, direction="sport"):
    sockets = subprocess.check_output(
        ["ss", "-Htnm4", "state", "established", "src", IP, "dst", IP, direction, "=", f":{port}"],
        text=True, timeout=4)
    memory = re.findall(r"skmem:\(([^)]+)\)", sockets)
    stats = {}
    for row in memory:
        for key, value in re.findall(r"(\w+?)(\d+)(?:,|$)", row):
            if key in ("r", "t", "f", "w", "o", "bl"):
                stats[key] = stats.get(key, 0) + int(value)
    return len(memory), stats


def snapshot(pid, port):
    check(pid)
    count, stats = socket_info(port)
    return dict(front_connections=count, kernel_skmem_bytes=stats, rss_kib=rss(pid),
                fds=len(os.listdir(f"/proc/{pid}/fd")))


def latency(times):
    values = sorted(times)
    return {f"p{q}_ms": round(1000 * values[math.ceil(len(values)*q/100) - 1], 4)
            for q in (50, 95, 99)}


def measure_requests(pid, port, duration, ctx=None, fresh=False):
    # One serial closed-loop client. Handshake samples also include TCP connect.
    samples, handshakes = [], []
    errors = timeouts = 0
    active = None if fresh else connect(port, ctx)
    start_cpu = cpu(pid)
    generator_cpu = time.process_time()
    start = CLOCK()
    try:
        while CLOCK() - start < duration:
            if len(samples) % 64 == 0:
                check(pid)
            tick = CLOCK()
            try:
                if fresh:
                    active = connect(port, ctx)
                    established = CLOCK()
                probe(active)
                samples.append(CLOCK() - tick)
                if fresh:
                    handshakes.append(established - tick)
            except (OSError, http_client.HTTPException) as exc:
                errors += 1
                timeouts += int(isinstance(exc, TimeoutError))
                if errors > 5 or not fresh:
                    raise
            finally:
                if fresh and active:
                    active.close()
    finally:
        if active:
            active.close()
    elapsed = CLOCK() - start
    assert samples
    result = dict(ok=len(samples), seconds=round(elapsed, 4), errors=errors, timeouts=timeouts,
                  error_rate=errors/(len(samples)+errors), rps=round(len(samples)/elapsed, 2),
                  server_cpu_s=round(cpu(pid)-start_cpu, 4),
                  generator_cpu_s=round(time.process_time()-generator_cpu, 4), **latency(samples))
    if handshakes:
        result["tcp_tls"] = dict(per_s=result["rps"], **latency(handshakes))
    return result


def hold(pid, mode, http, https, origin, h1, h2ctx):
    active = mode in ("h1_active", "h2_streams")
    multiplex = mode == "h2_streams"
    front = https if multiplex or mode == "tls_idle" else http
    clients, held, streams, rows = [], [], [], []
    with contextlib.ExitStack() as stack:
        for count in STEPS:
            added = count - len(held if active else clients)
            opens = added // PER_H2_SOCKET if multiplex else added
            for index in range(opens):
                if index % 32 == 0:
                    check(pid)
                ctx = h2ctx if multiplex else (h1 if mode == "tls_idle" else None)
                client = connect(front, ctx, "h2" if multiplex else "http/1.1")
                stack.callback(client.close)
                clients.append(client)
                if multiplex:
                    streams.append(Multiplex(client.sock))
                elif active:
                    get(client, "/hold")
                else:
                    probe(client)
            # Every held request must reach a distinct HTTP/1 upstream connection.
            if active:
                while len(held) < count:
                    conn, _ = origin.accept()
                    stack.callback(conn.close)
                    conn.settimeout(3)
                    with conn.makefile("rb") as stream:
                        assert stream.readline() == b"GET /hold HTTP/1.1\r\n"
                        assert http_client.parse_headers(stream)["Host"]
                    held.append(conn)
            time.sleep(SETTLE)
            result = measure_requests(pid, http, PROBE_S)
            if not active:
                for client in clients:
                    probe(client)
            time.sleep(0.08)
            stats = snapshot(pid, front)
            assert stats["front_connections"] == len(clients), stats
            rows.append(dict(held=count, probe=result, **stats))
        for conn in held:
            conn.sendall(RESPONSE)
            conn.close()
        if multiplex:
            for stream in streams:
                stream.finish()
        else:
            for client in clients:
                if active:
                    verify(client)
                else:
                    probe(client)
    increase = rows[-1]["rss_kib"] - rows[0]["rss_kib"]
    return dict(stages=rows, verified=STEPS[-1],
                additional_kib_per_unit=round(increase/(STEPS[-1] - STEPS[0]), 3))


def sample(server, binary, mode, folder):
    http, https = ports(2)
    with socket.socket() as origin:
        origin.settimeout(4)
        origin.bind((IP, 0))
        origin.listen(1024)
        name, text = config(server, http, https, origin.getsockname()[1])
        cfg = folder / name
        cfg.write_text(text)
        h1 = context(folder, "http/1.1")
        h2ctx = context(folder, "h2")
        args = [binary, "run", "--config" if server == "caddy" else "-c", cfg]
        start = CLOCK()
        with process(args, folder, CPUS[:2]) as proc:
            for _ in range(400):
                if proc.poll() is not None:
                    raise RuntimeError((folder / "server.log").read_text()[-2000:])
                try:
                    with contextlib.closing(connect(https, h1)) as client:
                        probe(client)
                    break
                except ConnectionRefusedError:
                    time.sleep(0.002)
            else:
                raise TimeoutError("startup")
            result = dict(startup_ms=round(1000*(CLOCK()-start), 3), idle_rss_kib=rss(proc.pid))
            if mode in ("tls_fresh", "tls_reuse"):
                measure_requests(proc.pid, https, WARMUP, h1, mode == "tls_fresh")
                result.update(measure_requests(proc.pid, https, MEASURE, h1, mode == "tls_fresh"))
            else:
                result.update(hold(proc.pid, mode, http, https, origin, h1, h2ctx))
            check(proc.pid)
            return result


def run(folder, bins, output):
    openssl(folder)
    result = dict(platform=platform.platform(), python=sys.version.split()[0], openssl=ssl.OPENSSL_VERSION,
                  h2=h2.__version__, affinity=CPUS, fd_limit=resource.getrlimit(resource.RLIMIT_NOFILE),
                  rss_ceiling_kib=MAX_RSS_KIB, tls_warmup_s=WARMUP, tls_measurement_s=MEASURE,
                  settle_s=SETTLE, probe_s=PROBE_S, repeats=REPEAT, streams_per_socket=PER_H2_SOCKET,
                  body_sha256=sha(OK), caddy=capture(bins["caddy"], "version"),
                  binaries={name: dict(sha256=sha(b.read_bytes()), bytes=b.stat().st_size)
                            for name,b in bins.items()}, rows=[])
    modes = ("h1_idle", "h1_active", "tls_idle", "h2_streams", "tls_fresh", "tls_reuse")
    if P256:
        result["client_groups"] = "prime256v1 only"
        modes = ("tls_fresh",)
    for mode in modes:
        for repeat in range(REPEAT):
            for server in list(bins)[::(-1)**repeat]:
                data = sample(server, bins[server], mode, folder)
                result["rows"].append(dict(server=server, mode=mode, repeat=repeat, **data))
                print(server, mode, repeat, data.get("additional_kib_per_unit", data.get("rps")), flush=True)
                output.write_text(json.dumps(result, indent=2) + "\n")
    summary = {}
    for row in result["rows"]:
        group = summary.setdefault(row["server"] + " " + row["mode"], {})
        fields = dict(startup_ms=row["startup_ms"], idle_rss_kib=row["idle_rss_kib"])
        if "stages" in row:
            stage = row["stages"][-1]
            fields.update(additional_kib=row["additional_kib_per_unit"], rss_kib=stage["rss_kib"],
                          fds=stage["fds"], probe_p99_ms=stage["probe"]["p99_ms"])
        else:
            fields.update(rps=row["rps"], p99_ms=row["p99_ms"], error_rate=row["error_rate"])
        for key, value in fields.items():
            group.setdefault(key, []).append(value)
    result["min_median_max"] = {
        name: {key: [min(vals), statistics.median(vals), max(vals)] for key, vals in fields.items()}
        for name, fields in summary.items()
    }
    output.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--formal", action="store_true")
    parser.add_argument("--lean", type=Path)
    parser.add_argument("--handshake-p256", action="store_true")
    parser.add_argument("--capacity", choices=("boundary", "scaled"))
    parser.add_argument("--steps", nargs="+", type=int, help="independent scaled stages, 1..10000")
    parser.add_argument("--modes", nargs="+", choices=("h1_idle", "h1_active", "tls_idle", "h2_streams"))
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--probe-rate", type=int, help="capacity API requests/s, 1..20000")
    parser.add_argument("--fd-limit", type=int, help="capacity run only, process soft limit up to 32768")
    options = guard(parser)
    if options.capacity:
        from capacity import main
        main(options, parser)
        sys.exit()
    if options.steps or options.modes or options.resume or options.fd_limit is not None or options.probe_rate is not None:
        parser.error("--steps, --modes, --resume --fd-limit and --probe-rate need --capacity")
    P256 = options.handshake_p256
    if options.output.exists():
        parser.error("choose a new output file")
    assert __debug__ and platform.system() == "Linux"
    CPUS = sorted(os.sched_getaffinity(0))[-6:]
    assert len(CPUS) >= 4 and resource.getrlimit(resource.RLIMIT_NOFILE)[0] >= 1200
    os.sched_setaffinity(0, CPUS[2:])
    bins = {"kubio": Path(os.environ["KUBIO"]).resolve(), "caddy": Path(os.environ["CADDY"]).resolve()}
    if options.lean:
        bins["kubio_lean"] = options.lean.resolve()
    assert sha(bins["caddy"].read_bytes()) == EXE_SHA, "expected official Caddy v2.11.9 linux amd64"
    WARMUP, MEASURE, REPEAT = (15, 60, 5) if options.formal else (0.25, 1.0, 2)
    SETTLE, PROBE_S = (15, 60) if options.formal else (0.2, 0.25)
    STOP = CLOCK() + (18000 if options.formal else 240)
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as tmp:
        run(Path(tmp), bins, options.output)
