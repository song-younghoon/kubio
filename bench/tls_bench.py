"""Controlled TLS 1.3 connection costs. Run only against children started here."""
import argparse
from scope import LEGACY, guard
from collections import Counter, defaultdict
import contextlib
import hashlib
import http.client
import math
import multiprocessing as mp
import os
from pathlib import Path
import platform
import shutil
import socket
import ssl
import statistics
import struct
import tempfile
import time

import connections as c
from experiment import checkpoint, environment, exclusive, restore, stamp
from run import EXE_SHA, capture, process, sha
from tls_profile import Profile

HRR_RANDOM = hashlib.sha256(b"HelloRetryRequest").digest()
GROUPS = {23: "secp256r1", 24: "secp384r1", 29: "X25519", 4588: "X25519MLKEM768"}
CERT_FILES = ("ca.pem", "leaf.pem", "leaf.key")
COUNT_KEYS = ("ok", "errors", "timeouts", "full", "resumed", "fallback_full", "hrr")


def server_hello(message):
    # RFC 8446 sections 4.1.3 and 4.2.8. Only observe metadata exposed by
    # OpenSSL. It still parses, authenticates and verifies the handshake.
    if (len(message) < 44 or message[0] != 2 or
            int.from_bytes(message[1:4], "big") != len(message) - 4):
        raise ValueError("invalid ServerHello")
    retry = message[6:38] == HRR_RANDOM
    offset = 42 + message[38]  # legacy_session_id_echo, cipher, compression
    size, = struct.unpack_from("!H", message, offset)
    offset += 2
    if offset + size != len(message):
        raise ValueError("invalid extension length")
    while offset < len(message):
        kind, length = struct.unpack_from("!HH", message, offset)
        offset += 4
        if offset + length > len(message):
            raise ValueError("truncated extension")
        if kind == 51 and length >= 2:
            group, = struct.unpack_from("!H", message, offset)
            return retry, GROUPS.get(group, f"0x{group:04x}")
        offset += length
    raise ValueError("missing TLS 1.3 key_share")


class FirstByte(http.client.HTTPResponse):
    def __init__(self, sock, *args, **kwargs):
        super().__init__(sock, *args, **kwargs)
        # Peek into the existing BufferedReader. Do not discard the status line.
        if not self.fp.peek(1):
            raise http.client.RemoteDisconnected("no response")
        sock.first_byte = c.CLOCK()


class Client:
    """One open connection or one session ticket per sequential lane."""

    def __init__(self, folder, group, mode):
        c.P256 = group == "p256"
        self.context = c.context(folder, "http/1.1")
        if group == "p384":
            self.context.set_ecdh_curve("secp384r1")
        self.context._msg_callback = self.trace
        self.mode = mode
        self.ticket = None
        self.active = None

    def trace(self, sock, direction, version, content, kind, message):
        if direction == "read" and content == 22 and kind == 2:
            retry, group = server_hello(message)
            if retry:
                self.retry_group = group
            else:
                self.group = group

    def wrap_socket(self, raw, server_hostname):
        self.retry_group = self.group = None
        self.connected = c.CLOCK()
        tls = self.context.wrap_socket(raw, server_hostname=server_hostname, session=self.ticket)
        self.established = c.CLOCK()
        if not self.group or self.retry_group not in (None, self.group):
            tls.close()
            raise RuntimeError("inconsistent negotiated group")
        return tls

    def open(self, port):
        if self.ticket is None:
            # Keep the original ALPN, TLS version and no-resumption guard.
            client = c.connect(port, self)
        else:
            client = http.client.HTTPConnection(c.IP, port, timeout=3)
            client.auto_open = 0
            try:
                client.connect()
                client.sock = self.wrap_socket(client.sock, c.HOST)
                assert client.sock.selected_alpn_protocol() == "http/1.1"
                assert client.sock.version() == "TLSv1.3"
            except BaseException:
                client.close()
                raise
        client.response_class = FirstByte
        return client

    def close(self):
        if self.active:
            self.active.close()

    def request(self, port, counts, groups, hist):
        start = c.CLOCK()
        if self.active is None:
            self.active = self.open(port)
        sock = self.active.sock
        try:
            get = c.CLOCK()
            c.probe(self.active)
            end = c.CLOCK()
            if self.mode != "reuse":
                groups[self.group] += 1
                counts["hrr"] += int(self.retry_group is not None)
                counts["resumed" if sock.session_reused else "full"] += 1
                if self.mode == "resume":
                    # TLS 1.3 NewSessionTicket is delivered after the handshake.
                    self.ticket = sock.session
                    if not self.ticket or not self.ticket.has_ticket:
                        raise RuntimeError("no TLS 1.3 ticket after verified GET")
                    if not sock.session_reused:
                        counts["fallback_full"] += 1
                        return
                observe(hist["tcp"], self.connected - start)
                observe(hist["tls"], self.established - self.connected)
            counts["ok"] += 1
            observe(hist["first_byte_from_get"], sock.first_byte - get)
            observe(hist["after_first_byte"], end - sock.first_byte)
            observe(hist["total"], end - start)
        finally:
            if self.mode != "reuse":
                self.active.close()
                self.active = None


def observe(hist, seconds):
    # Bounded histogram. Upper bounds in us, then 1 ms resolution above 10 ms.
    us = math.ceil(seconds * 1e6)
    hist[us if us <= 10000 else math.ceil(us / 1000) * 1000] += 1


def percentiles(hist):
    total = sum(hist.values())
    running = 0
    out = {}
    for us, n in sorted(hist.items()):
        running += n
        for p in (50, 95, 99):
            if 100*running >= p*total:
                out.setdefault(f"p{p}_ms", us / 1000)
    return out


def lane(pipe, cpuid, folder, port, group, mode, warmup, seconds):
    os.sched_setaffinity(0, [cpuid])
    with pipe, contextlib.closing(Client(folder, group, mode)) as client:
        # Bootstrap the first ticket and existing socket outside the window.
        until = c.CLOCK() + warmup
        while True:
            client.request(port, Counter(), Counter(), defaultdict(Counter))
            if c.CLOCK() >= until:
                break
        setup = dict(group=client.group, hrr=client.retry_group is not None)
        pipe.send(setup)
        start = pipe.recv()
        counts, groups, hist = Counter(), Counter(), defaultdict(Counter)
        time.sleep(max(0, start - c.CLOCK()))
        cpu = time.process_time()
        while c.CLOCK() < start + seconds:
            try:
                client.request(port, counts, groups, hist)
            except ssl.SSLError:
                raise
            except (OSError, http.client.HTTPException) as exc:
                counts["errors"] += 1
                counts["timeouts"] += int(isinstance(exc, TimeoutError))
                if counts["errors"] > 5 or mode == "reuse":
                    raise
        pipe.send((c.CLOCK(), time.process_time() - cpu, counts, groups, hist))


def stop(worker):
    worker.join(.2)
    if worker.is_alive():
        worker.kill()
        worker.join()
    worker.close()


def measure(pid, port, folder, cpus, group, mode, warmup, seconds):
    # Independent CPython processes avoid serialising TLS callbacks on the GIL.
    ctx = mp.get_context("spawn")
    pipes, workers = [], []
    deadline = c.CLOCK() + warmup + seconds + 12
    peaks = Counter()

    def receive(pipe):
        while True:
            peaks["server_rss_kib"] = max(peaks["server_rss_kib"], c.rss(pid))
            active = [w.pid for w in workers if w.is_alive()]
            try:
                clients = sum(c.rss(p) for p in active)
            except FileNotFoundError:  # A worker has just delivered its result.
                clients = 0
            peaks["generator_rss_kib"] = max(peaks["generator_rss_kib"], clients)
            if peaks["server_rss_kib"] > c.MAX_RSS_KIB or clients > 2*c.MAX_RSS_KIB:
                raise RuntimeError("RSS ceiling exceeded")
            if c.CLOCK() > deadline:
                raise TimeoutError("TLS experiment deadline")
            if pipe.poll(.1):
                return pipe.recv()

    with contextlib.ExitStack() as stack:
        for cpuid in cpus:
            parent, child = ctx.Pipe()
            stack.callback(parent.close)
            worker = ctx.Process(target=lane,
                                 args=(child, cpuid, folder, port, group, mode, warmup, seconds))
            worker.start()
            child.close()
            stack.callback(stop, worker)
            workers.append(worker)
            pipes.append(parent)
        setup = [receive(p) for p in pipes]
        start = c.CLOCK() + .02
        for pipe in pipes:
            pipe.send(start)
        time.sleep(max(0, start - c.CLOCK()))
        cpu = c.cpu(pid)
        results = [receive(p) for p in pipes]
        server_cpu = c.cpu(pid) - cpu
    elapsed = max(r[0] for r in results) - start
    counts, groups, hist = Counter(), Counter(), defaultdict(Counter)
    for _, _, row, shares, timings in results:
        counts.update(row)
        groups.update(shares)
        for key, values in timings.items():
            hist[key].update(values)
    ok = counts["ok"]
    return dict(**{k: counts[k] for k in COUNT_KEYS}, groups=groups,
                warmup_last_handshake=setup, rps=ok / elapsed, seconds=elapsed,
                server_cpu_s=server_cpu, generator_cpu_s=sum(r[1] for r in results),
                cpu_us_per_ok=server_cpu*1e6 / ok if ok else None,
                sampled_peak=peaks, latency={k: percentiles(v) for k, v in hist.items()})


def sample(folder, server, binary, trial, options, profiler):
    group, mode, clients = trial
    plain, port = c.ports(2)
    with socket.socket() as unused:
        unused.bind((c.IP, 0))
        name, body = c.config(server, plain, port, unused.getsockname()[1])
        cfg = folder / name
        cfg.write_text(body)
        command = [binary, "run", "--config" if server == "caddy" else "-c", cfg]
        c.P256 = group == "p256"
        ctx = c.context(folder, "http/1.1")
        if profiler:
            command = profiler.wrap(command)
        with process(command, folder, options.cpus[:2]) as child:
            for _ in range(400):
                if child.poll() is not None:
                    raise RuntimeError((folder / "server.log").read_text()[-2000:])
                try:
                    with contextlib.closing(c.connect(port, ctx)) as client:
                        c.probe(client)
                        cert = client.sock.getpeercert(binary_form=True)
                        assert sha(cert) == options.leaf_sha256
                    break
                except ConnectionRefusedError:
                    time.sleep(.002)
            else:
                raise TimeoutError("TLS server startup")
            if options.reference:
                c.STOP = c.CLOCK() + options.warmup + options.seconds + 12
                c.measure_requests(child.pid, port, options.warmup, ctx, mode == "full")
                row = c.measure_requests(child.pid, port, options.seconds, ctx, mode == "full")
            else:
                row = measure(child.pid, port, folder, options.cpus[2:2+clients], group,
                              mode, options.warmup, options.seconds)
    if profiler:
        row["profile"] = profiler.read()
    return row


def certificates(folder, cert_dir):
    if cert_dir:
        cert_dir = cert_dir.resolve()
        if not cert_dir.is_relative_to(Path(os.environ["TMPDIR"]).resolve()):
            raise ValueError("test certificate directory must be under TMPDIR")
        if not cert_dir.exists():
            cert_dir.mkdir(mode=0o700)
            c.openssl(cert_dir)
        for file in CERT_FILES:
            shutil.copy(cert_dir/file, folder/file)
    else:
        c.openssl(folder)
    if "ASN1 OID: prime256v1" not in capture("openssl", "x509", "-noout", "-text",
                                             "-in", folder / "leaf.pem"):
        raise ValueError("expected test certificate with P-256 key")
    return sha(ssl.PEM_cert_to_DER_cert((folder / "leaf.pem").read_text()))


def validate(rows, plan, reference):
    if len(rows) > len(plan):
        raise ValueError("unexpected extra rows")
    for row, expected in zip(rows, plan):
        if any(row[k] != v for k, v in expected.items()):
            raise ValueError("inconsistent trial order")
        if row["timeouts"] > row["errors"] or row["seconds"] <= 0:
            raise ValueError("invalid trial accounting")
        if reference:
            continue
        n = row["full"] + row["resumed"]
        mode = row["mode"]
        if (sum(row["groups"].values()) != n or row["hrr"] > n or
                n != (0 if mode == "reuse" else row["ok"] + row["fallback_full"]) or
                (mode == "resume" and row["full"] != row["fallback_full"]) or
                (mode != "resume" and (row["resumed"] or row["fallback_full"])) or
                (row["ok"] and "total" not in row["latency"])):
            raise ValueError("inconsistent handshake evidence")


def summary(rows):
    groups = defaultdict(lambda: defaultdict(list))
    for row in rows:
        key = " ".join(str(row[k]) for k in ("server", "group", "mode", "clients"))
        values = groups[key]
        values["rps"].append(row["rps"])
        if row["ok"]:
            values["cpu_us_per_ok"].append(row["server_cpu_s"]*1e6/row["ok"])
            total = row["latency"]["total"] if "latency" in row else row
            values["p99_ms"].append(total["p99_ms"])
    return {k: {m: [min(v), statistics.median(v), max(v)] for m, v in d.items()}
            for k, d in groups.items()}


def run(folder, options):
    bins = {name: Path(os.environ[name.upper()]).resolve() for name in LEGACY}
    if sha(bins["caddy"].read_bytes()) != EXE_SHA:
        raise ValueError("expected official Caddy 2.11.9")
    profiler = Profile(folder, bins["kubio"], options.profile_map) if options.profile_map else None
    options.leaf_sha256 = certificates(folder, options.cert_dir)
    if profiler:
        trials = [(group, "full", 4) for group in ("default", "p256", "p384")]
        servers = ["kubio"]
    elif options.reference:
        trials = [("default", "full", 1), ("default", "reuse", 1), ("p256", "full", 1)]
        servers = list(bins)
    else:
        modes = [("default", m) for m in ("full", "resume", "reuse")] + [("p256", "full")]
        trials = [(group, mode, lanes) for group, mode in modes for lanes in (1, 4)]
        servers = list(bins)
    plan = [dict(server=s, group=g, mode=m, clients=count, repeat=rep)
            for g, m, count in trials for rep in range(options.repeats)
            for s in servers[::(-1)**rep]]
    here = Path(__file__).parent
    inputs = [Path(__file__), Path(c.__file__), here / "tls_profile.py", here / "run.py",
              here / "experiment.py", here.parent / "tests" / "tls.py"]
    settings = environment(bins, options.cpus, inputs)
    settings.update(rss_limit_kib=c.MAX_RSS_KIB, generator_limit_kib=c.MAX_RSS_KIB*2,
                    previous_sha256=options.previous_sha, body_sha256=sha(c.OK),
                    certificate_key="ECDSA P-256", leaf_sha256=options.leaf_sha256,
                    certificate_sha256=sha((folder / "leaf.pem").read_bytes()),
                    tls="TLSv1.3", alpn="http/1.1", reference=options.reference,
                    tier="profile" if profiler else "formal" if options.formal else "short",
                    profile=profiler.metadata if profiler else None, warmup_s=options.warmup,
                    measurement_s=options.seconds, repeats=options.repeats, expected_rows=len(plan))
    result = restore(options.output, settings, options.resume)
    rows = result["rows"]
    validate(rows, plan, options.reference)
    if options.resume and result["complete"] != (len(rows) == len(plan)):
        raise ValueError("inconsistent checkpoint size")
    for spec in plan[len(rows):]:
        trial = spec["group"], spec["mode"], spec["clients"]
        server = spec["server"]
        row = sample(folder, server, bins[server], trial, options, profiler)
        rows.append({**spec, **row, "completed_utc": stamp()})
        validate(rows, plan, options.reference)
        result["complete"] = len(rows) == len(plan)
        if result["complete"]:
            result["summary_min_median_max"] = summary(rows)
        checkpoint(options.output, result)
        print(len(rows), "/", len(plan), server, *trial, round(row["rps"]),
              row.get("groups", {}), "HRR", row.get("hrr"), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--cert-dir", type=Path, required=True)
    parser.add_argument("--previous-sha", help="SHA-256 of the original release binary")
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--profile-map", type=Path)
    choice.add_argument("--reference", action="store_true")
    choice.add_argument("--formal", action="store_true")
    options = guard(parser)
    if not __debug__ or platform.machine() != "x86_64" or platform.system() != "Linux":
        parser.error("use normal CPython on Linux x86_64")
    if options.resume != options.output.exists():
        parser.error("choose a new file, or use --resume and --cert-dir with an existing checkpoint")
    if options.previous_sha and (len(options.previous_sha) != 64 or
                                 set(options.previous_sha) - set("0123456789abcdef")):
        parser.error("expected lowercase SHA-256")
    options.warmup, options.seconds, options.repeats = (15, 60, 5) if options.formal else (.5, 3, 2)
    if options.profile_map:
        options.seconds, options.repeats = 4, 2
    options.cpus = sorted(os.sched_getaffinity(0))[-6:]
    if len(options.cpus) < 6:
        parser.error("TLS test requires six logical CPUs")
    os.sched_setaffinity(0, options.cpus[2:])
    os.environ.pop("SSLKEYLOGFILE", None)
    with exclusive(), tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as tmp:
        run(Path(tmp), options)
