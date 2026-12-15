"""Withhold the first probe in a Caddyfile with only health_uri. Verify both servers."""

import argparse
import asyncio
import json
import os
import socket
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path

from m24_deadline import C_SHA
from m24_lifecycle import IP, Fixture, digest, require


def source(front, peer):
    return f"""{{
    admin off
    persist_config off
    auto_https off
}}
http://isolate.test:{front} {{
    bind {IP}
    reverse_proxy {IP}:{peer} {{
        health_uri /probe/a
    }}
}}
"""


async def run(files, root, data):
    gate = Fixture(root, files["X"], data)
    async with await asyncio.start_server(gate.serve, IP, 0) as server:
        peer = server.sockets[0].getsockname()[1]
        with socket.socket() as hold:
            hold.bind((IP, 0))
            gate.front = hold.getsockname()[1]
        data.update(front=gate.front, port=peer, servers={})
        caddyfile = root / "Caddyfile"
        caddyfile.write_text(source(gate.front, peer))
        data["input_sha256"] = digest(caddyfile)
        await asyncio.to_thread(
            subprocess.run,
            [
                files["cli"],
                "convert",
                caddyfile,
                "--out",
                gate.file,
                "--kubio",
                files["X"],
            ],
            timeout=3,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        data["toml"] = gate.file.read_text()
        for idx, role in enumerate(("C", "X")):
            args = ["--config", caddyfile] if role == "C" else ["-c", gate.file]
            row = data["servers"][role] = {"input": digest(args[-1])}
            env = dict(
                os.environ,
                HOME=str(root),
                XDG_DATA_HOME=str(root),
                XDG_CONFIG_HOME=str(root),
            )
            gate.child = process = await asyncio.create_subprocess_exec(
                files[role],
                "run",
                *args,
                cwd=root,
                env=env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                call = await gate.wait_call("/probe/a", idx)
                await gate.request("/b")
                async with asyncio.timeout(6):
                    while "eof_us" not in call:
                        await asyncio.sleep(0.004)
                await gate.request("/b")
                if role == "X":
                    await gate.sample("timeout", probe_timeouts_total=1)
            finally:
                if process.returncode is None:
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 2)
                except TimeoutError:
                    process.kill()
                    await process.wait()
                row["exit"] = process.returncode


def audit(data):
    import hashlib

    require(
        hashlib.sha256(source(data["front"], data["port"]).encode()).hexdigest()
        == data["input_sha256"]
        == data["servers"]["C"]["input"],
        "Caddy input",
    )
    require(
        hashlib.sha256(data["toml"].encode()).hexdigest()
        == data["servers"]["X"]["input"],
        "Kubio input",
    )
    (pool,) = tomllib.loads(data["toml"])["upstream"].values()
    require(
        pool["health_interval_ms"] == 30000
        and pool["health_timeout_ms"] == 5000
        and "header_timeout_ms" not in pool,
        "default settings",
    )
    calls = data["origin"]
    require(
        not data["errors"]
        and [c["path"] for c in calls] == ["/probe/a", "/b"] * 2
        and [c["status"] for c in data["requests"]] == [200, 503] * 2,
        "routes",
    )
    result = {}
    for i, role in enumerate(("C", "X")):
        probe, normal = calls[i * 2 : i * 2 + 2]
        live, down = data["requests"][i * 2 : i * 2 + 2]
        ms = (probe["eof_us"] - probe["rx_us"]) / 1000
        require(
            4600 <= ms <= 5500
            and probe["rx_us"]
            <= live["start_us"]
            < normal["rx_us"]
            < live["end_us"]
            < probe["eof_us"]
            <= down["start_us"]
            and data["servers"][role]["exit"] == 0,
            "default timeout",
        )
        result[role] = ms
    require(data["samples"]["timeout"]["targets"] == [[False]], "state")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("cli", "kubio", "caddy", "output", "audit"):
        parser.add_argument("--" + key, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    path = args.audit or args.output
    plan = path.with_suffix(".plan.json")
    if not args.audit:
        files = {"C": args.caddy, "X": args.kubio, "cli": args.cli}
        spec = {
            "sha256": {k: digest(v) for k, v in files.items()},
            "expected": "two first GETs expire in 4600..5500ms. 200 before, 503 after. M24 30000 interval and 5000 timeout",
            "cap_s": 20,
            "estimate_s": 14,
        }
        require(not path.exists() and spec["sha256"]["C"] == C_SHA, "fresh reference")
        if args.dry_run:
            with plan.open("x") as f:
                json.dump(spec, f, indent=2)
            return
        require(json.loads(plan.read_bytes()) == spec, "dry-run first")
        start = time.monotonic()
        data = {"plan": digest(plan)}
        try:
            with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
                asyncio.run(asyncio.wait_for(run(files, Path(tmp), data), 17))
        finally:
            data["elapsed_s"] = time.monotonic() - start
            with path.open("x") as f:
                json.dump(data, f, indent=2)
    saved = json.loads(path.read_bytes())
    require(
        saved["plan"] == digest(plan) and 0 < saved["elapsed_s"] < 20, "plan or budget"
    )
    print(json.dumps(audit(saved)))


if __name__ == "__main__":
    main()
