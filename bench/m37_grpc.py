"""M37 candidate. Compare gRPC client observations, HTTP access records and origin calls."""

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1] / "tests"
CLIENTS = {"A": "192.0.2.10", "B": "192.0.2.11", "C": "192.0.2.99"}
CASES = [
    ["A", 200, "OK", "forwarded", 2],
    ["A", 429, "UNAVAILABLE", "limited", 0],
    ["C", 403, "PERMISSION_DENIED", "acl_denied", 0],
    ["B", 200, "OK", "forwarded", 2],
]
OPTIONS = [
    ("grpc.ssl_target_name_override", "manual.test"),
    ("grpc.enable_http_proxy", 0),
    ("grpc.enable_retries", 0),
]
RPC = "/kubio.Local/Echo"


def config(http, https, origin):
    return f'''[server]
http_listen="127.0.0.1:{http}"
https_listen="127.0.0.1:{https}"
access_log=true
[server.limits]
grace_s=1
[upstream.grpc]
targets=["h2c://127.0.0.1:{origin}"]
retries=0
[[site]]
host="manual.test"
tls={{cert="leaf.pem",key="leaf.key"}}
[site.client_ip]
trusted_proxies=["127.0.0.1/32"]
require_proxy=true
[site.rate_limit.stream]
requests=1
period_ms=60000
burst=1
max_clients=2
[[site.route]]
path="{RPC}"
allow_cidrs=["192.0.2.0/24"]
deny_cidrs=["192.0.2.99/32"]
rate_limit="stream"
upstream="grpc"
'''


def digest(data):
    return hashlib.sha256(data).hexdigest()


def plan():
    return {
        "schema": "m37.grpc.1",
        "columns": "client,http,grpc,policy,echoes",
        "cases": CASES,
        "cap_s": 15,
        "budget_s": {"fixture": 4, "four_calls": 7, "cleanup": 4},
        "config_template": digest(config(0, 0, 0).encode()),
        "fixtures": {
            n: digest((TESTS / n).read_bytes())
            for n in ("proxy_grpc.py", "tls.py", "proxy.py")
        },
        "retries": 0,
        "tls": "verified h2 to manual.test, local h2c origin",
    }


def check(condition, context):
    if not condition:
        raise ValueError("grpc: " + context)


def call(channel, i, tag):
    import grpc

    # The second request message is gated by reception of the first response.
    ready = threading.Event()

    def messages():
        yield b"one"
        if ready.wait(1.5):
            yield b"two"

    stream = channel.stream_stream(RPC)(
        messages(),
        timeout=2,
        metadata=(("x-forwarded-for", CLIENTS[tag]), ("x-operation", str(i))),
    )
    payload = []
    try:
        for frame in stream:
            payload.append(frame)
            ready.set()
    except grpc.RpcError:
        pass
    finally:
        ready.set()
    return {
        "id": i,
        "client": tag,
        "grpc": stream.code().name,
        "echoes": len(payload),
        "exact": payload == [b"echo:one", b"echo:two"],
        "initial": dict(stream.initial_metadata() or ()).get("origin") == "loopback",
        "trailers": dict(stream.trailing_metadata() or ()).get("stream-result")
        == "complete",
    }


def collect_log(log, data):
    log.seek(0)
    for raw in log:
        if not raw.startswith(b"{"):
            continue
        row = json.loads(raw)
        if row.get("event") != "access":
            continue
        data["access"].append(
            {
                k: row[k]
                for k in (
                    "request_id",
                    "generation",
                    "status",
                    "policy",
                    "retries",
                    "target",
                )
            }
        )
        if any(v.encode() in raw for v in [*CLIENTS.values(), "127.0.0.1", RPC]):
            data["leaks"] += 1


def exercise(root, binary, data, pool):
    sys.path.insert(0, str(TESTS))
    import grpc
    from proxy_grpc import HERE, echo, openssl, ports

    from proxy import wait_until

    openssl(root)
    data["grpcio"] = grpc.__version__

    def origin(requests, context):
        fields = context.invocation_metadata()
        addresses = [v for k, v in fields if k == "x-forwarded-for"]
        calls = [int(v) for k, v in fields if k == "x-operation"]
        rec = {
            "ids": calls,
            "xff": [
                next((k for k, v in CLIENTS.items() if v == addr), "unknown")
                for addr in addresses
            ],
            "messages": 0,
        }
        data["receipts"].append(rec)
        for message in echo(requests, context):
            rec["messages"] += 1
            yield message

    service = grpc.server(pool)
    service.add_generic_rpc_handlers(
        (
            grpc.method_handlers_generic_handler(
                "kubio.Local", {"Echo": grpc.stream_stream_rpc_method_handler(origin)}
            ),
        )
    )
    upstream = service.add_insecure_port(f"{HERE}:0")
    service.start()
    try:
        http, https = ports(2)
        data["ports"] = [http, https, upstream]
        cfg = root / "grpc.toml"
        cfg.write_text(config(*data["ports"]))
        data["config"] = digest(cfg.read_bytes())
        credentials = grpc.ssl_channel_credentials((root / "ca.pem").read_bytes())

        def status():
            p = subprocess.run(
                [binary, "status", "-c", cfg],
                capture_output=True,
                timeout=1,
                check=False,
            )
            return json.loads(p.stdout) if not p.returncode else {}

        with (
            tempfile.TemporaryFile() as log,
            subprocess.Popen(
                [binary, "run", "-c", cfg], stdout=subprocess.DEVNULL, stderr=log
            ) as proc,
        ):
            try:
                wait_until(lambda: status().get("ready"), 2)
                with grpc.secure_channel(
                    f"{HERE}:{https}", credentials, OPTIONS
                ) as channel:
                    grpc.channel_ready_future(channel).result(timeout=2)
                    for i, (tag, *_) in enumerate(CASES, 1):
                        data["client"].append(call(channel, i, tag))
                wait_until(lambda: status().get("active_requests") == 0, 1)
                s = status()
                (data["policy"],) = s["client_policies"]
                data["drain"] = [
                    s[k]
                    for k in ("active_requests", "upstream_in_use", "upstream_waiting")
                ]
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except BaseException:
                        proc.kill()
                        proc.wait()
                        raise
                data["exit"] = proc.returncode
                collect_log(log, data)
    finally:
        service.stop(0).wait(1)


def audit(data):
    check(data["plan"] == plan() and len(data["binary"]) == 64, "inputs")
    check(data["config"] == digest(config(*data["ports"]).encode()), "config")
    check(
        0 < data["seconds"] <= 15
        and data["exit"] == data["leaks"] == 0
        and data["drain"] == [0, 0, 0],
        "cleanup and privacy",
    )
    access = sorted(data["access"], key=lambda r: r["request_id"])
    check(len(access) == len(data["client"]) == len(CASES), "RPC count")
    expected = []
    report = []
    for i, (log, r, case) in enumerate(
        zip(access, data["client"], CASES, strict=True), 1
    ):
        tag, http, code, reason, count = case
        check(
            log["request_id"] == r["id"] == i
            and log["generation"] == 1
            and log["retries"] == 0,
            "order",
        )
        check(
            log["target"] == (0 if count else None)
            and log["status"] == http
            and log["policy"] == reason,
            "HTTP",
        )
        check(
            r["client"] == tag and r["grpc"] == code and r["echoes"] == count, "client"
        )
        check(
            [r[k] for k in ("initial", "trailers", "exact")] == [bool(count)] * 3,
            "frames",
        )
        if count:
            expected.append({"ids": [i], "xff": [tag], "messages": count})
        report.append(
            [r["client"], log["status"], r["grpc"], log["policy"], r["echoes"]]
        )
    check(data["receipts"] == expected, "origin")
    p = data["policy"]
    (limit,) = p["limits"]
    check(
        p["acl_denied"] == 1
        and p["forwarded"] == 4
        and (limit["entries"], limit["allowed"], limit["limited"], limit["saturated"])
        == (2, 2, 1, 0),
        "token count",
    )
    return {
        "contracts": len(report),
        "rows": report,
        "origin_calls": len(expected),
        "leaks": data["leaks"],
        "binary": data["binary"],
        "seconds": data["seconds"],
    }


def verify(root):
    root = Path(root)
    if (root / "grpc.plan.json").exists():
        check(json.loads((root / "grpc.plan.json").read_text()) == plan(), "dry run")
    return audit(json.loads((root / "grpc.json").read_text()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.dry_run:
        print(json.dumps(plan(), sort_keys=True))
        return
    if args.output.exists() or args.output.is_symlink():
        parser.error("use a new output")
    start = time.monotonic()
    binary = Path(os.environ["KUBIO"]).resolve(strict=True)
    data = {
        "plan": plan(),
        "binary": digest(binary.read_bytes()),
        "client": [],
        "access": [],
        "receipts": [],
        "leaks": 0,
    }

    def timeout(*_):
        raise TimeoutError("grpc deadline")

    signal.signal(signal.SIGALRM, timeout)
    signal.signal(signal.SIGTERM, timeout)
    signal.alarm(11)
    try:
        with (
            tempfile.TemporaryDirectory(prefix="g37.") as folder,
            ThreadPoolExecutor(max_workers=3) as pool,
        ):
            exercise(Path(folder), binary, data, pool)
    finally:
        signal.alarm(0)
        data["seconds"] = time.monotonic() - start
        with args.output.open("x") as out:
            print(json.dumps(data, sort_keys=True), file=out)
    print(json.dumps(audit(data), sort_keys=True))


if __name__ == "__main__":
    main()
