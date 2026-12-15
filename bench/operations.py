"""Quick, local-only cost comparison for gzip, access logs and CLI reloads."""
import argparse
from scope import LEGACY, legacy
import gzip
import http.client
import io
import json
import os
from pathlib import Path
import platform
import resource
import socket
import subprocess as sp
import tempfile
import time

from run import DATA, EXE_SHA, HERE, TYPE, capture, process, request, sha, summary

MODES = ["plain", "gzip", "gzip_log", "gzip_log_reload"]
RATE, CONCURRENCY, WARMUP, DURATION, REPEATS = 5000, 32, 0.5, 1, 2
CPUS = sorted(os.sched_getaffinity(0))[:6]
LOOPBACK = "127.0.0.1"
RELOAD_TIMES = (0.15, 0.35, 0.55, 0.75)
MAX_RSS = 262144


def config(name, folder, port, mode, version):
    legacy(name)
    payload = DATA.decode()
    encode, logs = "gzip" in mode, "log" in mode
    if name == "kubio":
        path = folder / "site.toml"
        path.write_text(f"""[server]
http_listen = "{LOOPBACK}:{port}"
access_log = {str(logs).lower()}
[[site]]
host = "localhost"
tls = "off"
compress = {str(encode).lower()}
[[site.route]]
path = "/version"
respond = {{ status = 200, body = "v{version}" }}
[[site.route]]
path = "/payload"
respond = {{ status = 200, body = "{payload}" }}
""")
        return path
    path = folder / "Caddyfile"
    coding = "encode {\n        gzip 1\n    }" if encode else ""
    log = "log {\n        output stderr\n        format json\n    }" if logs else ""
    path.write_text(f"""{{
    admin unix/{folder}/admin.sock
    auto_https off
    persist_config off
}}
http://localhost:{port} {{
    bind {LOOPBACK}
    {log}
    {coding}
    respond /version "v{version}" 200
    respond /payload "{payload}" 200
}}
""")
    return path


def validate(port, compressed):
    conn = http.client.HTTPConnection(LOOPBACK, port, timeout=2)
    try:
        conn.request("GET", "/payload", headers={
            "Host": "localhost", "Accept-Encoding": "gzip" if compressed else "identity",
        })
        resp = conn.getresponse()
        raw = resp.read(4097)
        assert resp.status == 200 and len(raw) <= 4096
        assert resp.getheader("Content-Type") == TYPE, resp.headers
        assert resp.getheader("Content-Encoding") == ("gzip" if compressed else None)
        if compressed:
            assert "accept-encoding" in resp.getheader("Vary", "").lower()
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as decoder:
                body = decoder.read(len(DATA) + 1)
        else:
            body = raw
        assert len(body) == len(DATA) and sha(body) == sha(DATA)
        return len(raw)
    finally:
        conn.close()


def probe(port, version):
    status, _, length, digest = request(port, "GET", "/version")
    expected = f"v{version}".encode()
    assert status == 200 and length == len(expected) and digest == sha(expected)


def control(name, binary, command, folder, path):
    env = dict(os.environ, HOME=str(folder), XDG_DATA_HOME=str(folder), XDG_CONFIG_HOME=str(folder),
               GOMAXPROCS="1")
    args = [binary, command]
    if name == "kubio":
        args += ["-c", path]
    else:
        args += ["--address", f"unix/{folder}/admin.sock", "--config", path]
    return sp.check_output(["taskset", "-c", str(CPUS[-1]), *args], cwd=folder, env=env,
                           timeout=3, stderr=sp.PIPE, text=True)


def switch(name, binary, folder, port, mode, version):
    path = config(name, folder, port, mode, version)
    start = time.perf_counter()
    control(name, binary, "reload", folder, path)
    elapsed = 1000 * (time.perf_counter() - start)
    probe(port, version)
    return elapsed


def drive(load, pid, port, name, binary, folder, mode):
    cmd = ["taskset", "-c", ",".join(map(str, CPUS[2:-1])), load,
           "-url", f"http://{LOOPBACK}:{port}/payload", "-rate", str(RATE),
           "-concurrency", str(CONCURRENCY), "-type", TYPE, "-max-bytes", str(len(DATA)),
           "-sha256", sha(DATA), "-warmup", f"{WARMUP}s", "-duration", f"{DURATION}s",
           "-max-rss-kib", str(MAX_RSS), "-pid", str(pid)]
    if "gzip" in mode:
        cmd.append("-gzip")
    reload_ms = []
    with sp.Popen(cmd, stdout=sp.PIPE) as worker:
        try:
            start = time.monotonic() + WARMUP
            if "reload" in mode:
                for version, offset in enumerate(RELOAD_TIMES, 1):
                    time.sleep(max(0, start + offset - time.monotonic()))
                    assert worker.poll() is None, "load process ended before reload"
                    reload_ms.append(switch(name, binary, folder, port, mode, version))
                    assert time.monotonic() < start + DURATION, "reload outside test window"
            raw, _ = worker.communicate(timeout=WARMUP + DURATION + 5)
            assert worker.returncode == 0
        finally:
            if worker.poll() is None:
                worker.kill()
    row = json.loads(raw)
    assert row["ok"] and row["errors"] <= RATE * DURATION * .05, row
    row["cpu_us_per_ok"] = row["server_cpu_s"] * 1e6 / row["ok"]
    row["failure_rate"] = (row["errors"] + row["missed"]) / (RATE * DURATION)
    row["reload_ms"] = reload_ms
    if reload_ms:
        row["mean_reload_ms"] = sum(reload_ms) / len(reload_ms)
    return row


def logs(folder):
    count = size = 0
    with (folder / "server.log").open("rb") as lines:
        for line in lines:
            if not line.startswith(b"{"):
                continue
            record = json.loads(line)
            if "status" in record and ("request_id" in record or "request" in record):
                count += 1
                size += len(line)
    return count, size


def trial(load, name, binary, folder, mode, repeat, check):
    folder.mkdir()
    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        port = sock.getsockname()[1]
    path = config(name, folder, port, mode, 0)
    cmd = [binary, "run", "--config" if name == "caddy" else "-c", path]
    start = time.perf_counter()
    with process(cmd, folder, CPUS[:2]) as proc:
        for _ in range(400):
            if proc.poll() is not None:
                raise RuntimeError((folder / "server.log").read_text()[-2000:])
            try:
                probe(port, 0)
                break
            except OSError:
                time.sleep(.005)
        else:
            raise TimeoutError(name)
        startup = 1000 * (time.perf_counter() - start)
        idle = int(Path(f"/proc/{proc.pid}/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE") // 1024
        payload = validate(port, "gzip" in mode)
        if check:
            switch(name, binary, folder, port, mode, 1)
            assert payload == validate(port, "gzip" in mode)
            return
        row = drive(load, proc.pid, port, name, binary, folder, mode)
        if name == "kubio":
            metrics = json.loads(control(name, binary, "status", folder, path))
            row["dropped_logs"] = metrics["log_dropped_total"]
            assert row["dropped_logs"] == 0
            assert metrics["reload_success_total"] == len(row["reload_ms"])
    count, size = logs(folder)
    if "log" in mode:
        assert count >= row["ok"], (name, count, row["ok"])
    else:
        assert count == 0
    row.update(server=name, case=mode, rate=RATE, repeat=repeat, startup_ms=startup,
               idle_rss_kib=idle, wire_body_bytes=payload, log_records=count, log_bytes=size)
    return row


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check", action="store_true", help="validate responses and reload only")
    options = parser.parse_args()
    if not options.check and (not options.output or options.output.exists()):
        parser.error("specify an unused --output path")
    assert platform.machine() == "x86_64" and len(CPUS) == 6
    os.sched_setaffinity(0, CPUS[-1:])
    bins = {name: Path(os.environ[name.upper()]).resolve() for name in LEGACY}
    assert sha(bins["caddy"].read_bytes()) == EXE_SHA
    result = dict(platform=platform.platform(), cpu=capture("lscpu").split("Model name:")[-1].splitlines()[0].strip(),
                  affinity=CPUS, fd_limit=resource.getrlimit(resource.RLIMIT_NOFILE),
                  go=capture("go", "version"), rust=capture("rustc", "--version"),
                  caddy=capture(bins["caddy"], "version"), protocol="h1 keep-alive", mode="quick",
                  rate=RATE, warmup_s=WARMUP, measurement_s=DURATION, repeats=REPEATS,
                  concurrency=CONCURRENCY, max_rss_kib=MAX_RSS, reload_at_s=RELOAD_TIMES,
                  body_bytes=len(DATA), body_sha256=sha(DATA), response_type=TYPE,
                  executable={k: {"bytes": v.stat().st_size, "sha256": sha(v.read_bytes())}
                              for k, v in bins.items()}, rows=[])
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as tmp:
        root = Path(tmp)
        for mode in MODES:
            for name, binary in bins.items():
                trial(None, name, binary, root / f"check_{mode}_{name}", mode, 0, True)
        print("Both servers passed response and reload checks", flush=True)
        if options.check:
            return
        env = dict(os.environ, GOTMPDIR=tmp, GOCACHE=str(root.parent / "gocache"))
        load = root / "load"
        sp.run(["go", "build", "-o", load, HERE / "load.go"], check=True, env=env, timeout=120)
        for mode in MODES:
            for repeat in range(REPEATS):
                for name in list(bins)[::(-1)**repeat]:
                    folder = root / f"{mode}_{repeat}_{name}"
                    row = trial(load, name, bins[name], folder, mode, repeat, False)
                    result["rows"].append(row)
                    result["summary_min_median_max"] = summary(result["rows"])
                    options.output.write_text(json.dumps(result, indent=2) + "\n")
                    print(name, mode, row["ok"], row["errors"], row["missed"], row["p99_ms"], flush=True)


if __name__ == "__main__":
    main()
