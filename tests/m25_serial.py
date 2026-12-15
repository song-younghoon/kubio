"""Compare serialized probe decisions against actual user GET receipts."""

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import m24_deadline as prior
from m24_deadline import C_SHA, HOST, IP, Trial, require, save, sha

# Each row uses a fresh process. An initial "-" state is induced with a real F.
# passes, fails, precondition, sequence, number of origins.
CASES = {
    "fails2": (None, 2, "", "FSFF", 2),
    "passes2": (2, None, "F", "SFSS", 2),
    "fails3": (None, 3, "", "FFSFFF", 2),
    "passes3": (3, None, "F", "SSFSSS", 2),
    "both": (3, 2, "", "FFSSFSSS", 2),
    "implicit": (None, None, "", "FSFS", 2),
    "ones": (1, 1, "", "FSFS", 2),
    "passes1": (1, None, "", "FSFS", 2),
    "fails1": (None, 1, "", "FSFS", 2),
    "preloaded": (3, 2, "", "SSSSFFSSS", 2),
    "alone": (3, 2, "", "FFSSFSSS", 1),
}
INTERVAL = 125


def model(case):
    passes, fails, before, series, _ = CASES[case]
    active = True
    result = ""
    script = before + series
    for i in range(1, len(script) + 1):
        seq = script[:i]
        if seq.endswith("F" * (fails or 1)):
            active = False
        if seq.endswith("S" * (passes or 1)):
            active = True
        result += "+" if active else "-"
    return result


def plan(arm, binary, digest):
    require(arm in ("C", "X") and (arm != "C" or digest == C_SHA), "reference")
    return {
        "schema": "m25-serial-1",
        "arm": arm,
        "binary": binary,
        "sha256": digest,
        "sources": {
            f.name: sha(f)
            for f in [
                Path(__file__),
                Path(prior.__file__),
                Path(prior.__file__).with_name("m24_deadline_audit.py"),
            ]
        },
        "cap_s": 24,
        "estimate_s": {"setup": 2, "warmup": 0, "exercise": 9, "cleanup": 1},
        "interval_ms": INTERVAL,
        "method": "One process per case. First controlled A probe is #1. No next probe before snapshots and 4 user requests. Record Caddy events and Kubio status. No Caddy sequence presumed. + available, - excluded. For 2 origins B is always healthy. For 1 origin exclusion means 503 and no receipt.",
        "cases": {
            k: {
                "passes": p,
                "fails": f,
                "precondition": b,
                "sequence": s,
                "origins": n,
                "expected_X": model(k),
            }
            for k, (p, f, b, s, n) in CASES.items()
        },
    }


def config(arm, case, ports):
    passes, fails, _, _, n = CASES[case]
    front = f"{IP}:{ports['front']}"
    origins = [f"{IP}:{ports[t]}" for t in "AB"[:n]]
    opts = {"health_passes": passes, "health_fails": fails}
    if arm == "C":
        extra = "".join(f"        {k} {v}\n" for k, v in opts.items() if v)
        return f"""{{
    debug
    admin off
    persist_config off
    auto_https off
}}
http://{HOST}:{ports["front"]} {{
    bind {IP}
    reverse_proxy {" ".join(origins)} {{
        lb_policy round_robin
        health_uri /health
        health_interval {INTERVAL}ms
        health_timeout 500ms
{extra}    }}
}}
"""
    extra = "".join(f"{k} = {v}\n" for k, v in opts.items() if v)
    return f"""[server]
http_listen = "{front}"

[upstream.pool]
targets = {json.dumps(["http://" + addr for addr in origins])}
balance = "round_robin"
health_path = "/health"
health_interval_ms = {INTERVAL}
health_timeout_ms = 500
{extra}
[[site]]
host = "{HOST}"
tls = "off"
[[site.route]]
upstream = "pool"
"""


class Serial(Trial):
    def __init__(self, arm, folder, data, case):
        super().__init__(arm, folder, data)
        self.case = case
        _, _, before, seq, n = CASES[case]
        self.series = before + seq
        self.state = dict.fromkeys("AB"[:n], True)
        self.ready = asyncio.Queue()
        self.probes_seen = dict.fromkeys(self.state, 0)
        del data["phases"]

    async def origin(self, name, reader, writer):
        task = asyncio.current_task()
        self.children.add(task)
        accept = self.now()
        try:
            async with asyncio.timeout(1):
                request = await reader.readuntil(b"\r\n\r\n")
                method, path, _ = request.split(b" ", 2)
                require(method == b"GET", "method")
                probe = path == b"/health"
                number = 0 if probe else int(path.removeprefix(b"/req/"))
                code = 200
                if probe:
                    self.probes_seen[name] += 1
                index = self.probes_seen[name] if probe else 0
                if (
                    probe
                    and name == "A"
                    and index <= len(self.series)
                    and self.series[index - 1] == "F"
                ):
                    code = 503
                row = {
                    "id": number,
                    "probe": index,
                    "target": name,
                    "accept_us": accept,
                    "rx_us": self.now(),
                    "status": code,
                }
                self.data["origins"].append(row)
                row["header_us"] = self.now()
                writer.write(
                    f"HTTP/1.1 {code} Test\r\nContent-Length: 1\r\nConnection: close\r\n\r\n{name}".encode()
                )
                await writer.drain()
                require(not await reader.read(1), "peer data")
                row["eof_us"] = self.now()
                if probe and name == "A":
                    self.ready.put_nowait(index)
        except Exception as exc:  # noqa: BLE001 - avoid raw request logging
            self.data["errors"].append(type(exc).__name__)
        finally:
            writer.close()
            self.children.discard(task)

    async def sample(self, label):
        status = await self.status()
        self.data["snapshots"][label] = {"us": self.now(), **status}

    async def execute(self, binary):
        servers = []
        proc = log = None
        folder = self.folder
        try:
            for key in [*self.state, "front"]:
                srv = await asyncio.start_server(
                    lambda r, w, k=key: self.origin(k, r, w), IP, 0
                )
                servers.append(srv)
                self.data["ports"][key] = srv.sockets[0].getsockname()[1]
            servers[-1].close()
            await servers[-1].wait_closed()
            c = self.arm == "C"
            file = folder / ("Caddyfile" if c else "kubio.toml")
            text = config(self.arm, self.case, self.data["ports"])
            file.write_text(text)
            self.data.update(config=text, config_sha256=sha(file), generation=1)
            env = os.environ | {
                "HOME": str(folder),
                "XDG_CONFIG_HOME": str(folder),
                "XDG_DATA_HOME": str(folder),
                "NO_PROXY": "*",
                "no_proxy": "*",
            }
            args = ["--config" if c else "-c", file.name]
            checked = await asyncio.to_thread(
                subprocess.run,
                [binary, "adapt" if c else "check", *args],
                capture_output=True,
                cwd=folder,
                env=env,
                timeout=2,
                check=False,
            )
            self.data["check_exit"] = checked.returncode
            require(not checked.returncode, "configuration")
            self.data["run_sha256"] = sha(file)
            proc = await asyncio.create_subprocess_exec(
                binary,
                "run",
                *args,
                cwd=folder,
                env=env,
                stderr=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
            )
            log = asyncio.create_task(self.logs(proc))
            for i in range(1, len(self.series) + 1):
                require(
                    await asyncio.wait_for(self.ready.get(), 1) == i, "serial probe"
                )
                # EOF is a wire observation. Allow log delivery, then bracket real
                # receipts with independent routing-state observations.
                await asyncio.sleep(0.024)
                await self.sample(str(i))
                await self.routes(str(i))
                await self.sample(f"{i}-after")
                require(self.probes_seen["A"] == i, "overlap")
        finally:
            if proc:
                if proc.returncode is None:
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 1)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
                self.data["exit"] = proc.returncode
            for srv in servers:
                srv.close()
                await srv.wait_closed()
            if self.children:
                await asyncio.gather(*self.children)
            if log:
                await log


def inspect(arm, case, row):
    _, _, before, series, n = CASES[case]
    require(
        not row["errors"]
        and row["check_exit"] == row["exit"] == 0
        and row["generation"] == 1,
        "process",
    )
    require(
        config(arm, case, row["ports"]) == row["config"]
        and hashlib.sha256(row["config"].encode()).hexdigest()
        == row["config_sha256"]
        == row["run_sha256"],
        "input",
    )
    script = before + series
    origins = row["origins"]
    users = row["clients"]
    require(
        [r["id"] for r in users] == list(range(1, 4 * len(script) + 1)), "request ids"
    )
    probes = [r for r in origins if r["probe"] and r["target"] == "A"]
    require(len(probes) == len(script), "extra probe")
    require(
        all(
            r["accept_us"] <= r["rx_us"] <= r["header_us"] <= r["eof_us"]
            for r in origins
        ),
        "wire order",
    )
    require(all(r["status"] == 200 for r in origins if r["target"] == "B"), "healthy B")
    actual = ""
    user_targets = []
    last = 0
    for i, (probe, outcome) in enumerate(zip(probes, script, strict=True), 1):
        pre, post = [row["snapshots"][label] for label in (str(i), f"{i}-after")]
        require(
            last < probe["rx_us"]
            and probe["probe"] == i
            and probe["status"] == (200 if outcome == "S" else 503)
            and probe["eof_us"] <= pre["us"],
            "serial result",
        )
        require(pre["targets"] == post["targets"], "changed during sampling")
        healthy = pre["targets"][0][0]
        allowed = ("A" if healthy else "") + ("B" if n == 2 else "")
        require(pre["targets"] == [[k in allowed for k in "AB"[:n]]], "target state")
        if arm == "X":
            require(
                pre["generation"] == post["generation"] == 1
                and post["upstream_in_use"] == 0,
                "leases",
            )
        actual += "+" if healthy else "-"
        group = [r for r in users if r["label"] == str(i)]
        require(
            len(group) == 4 and {r["target"] for r in group} == set(allowed or [""]),
            "routing",
        )
        for user in group:
            calls = [r for r in origins if r["id"] == user["id"]]
            require(
                pre["us"] <= user["start_us"] <= user["end_us"] <= post["us"], "samples"
            )
            if allowed:
                require(
                    len(calls) == 1
                    and user["status"] == calls[0]["status"] == 200
                    and user["target"] == calls[0]["target"]
                    and user["start_us"]
                    <= calls[0]["rx_us"]
                    <= calls[0]["header_us"]
                    <= user["end_us"],
                    "origin",
                )
            else:
                require(user["status"] == 503 and not calls, "single origin")
        user_targets.append("".join(r["target"] for r in group) or "503x4")
        last = post["us"]
    if arm == "C":
        transitions = [
            (i, h == "+") for i, h in enumerate(actual, 1) if h != ("+" + actual)[i - 1]
        ]
        require(len(transitions) == len(row["events"]), "events")
        for event, (i, up) in zip(row["events"], transitions, strict=True):
            require(
                event["target"] == "A"
                and event["healthy"] == up
                and probes[i - 1]["header_us"]
                <= event["us"]
                <= row["snapshots"][str(i)]["us"],
                "event order",
            )
    else:
        require(actual == model(case), "consecutive model " + case)
    require(not before or actual[0] == "-", "initial exclusion")
    return {
        "script": script,
        "expected_X": model(case),
        "observed": actual,
        "users": user_targets,
    }


def audit(path):
    seal = path.with_suffix(".plan.json")
    spec = json.loads(seal.read_bytes())
    raw = json.loads(path.read_bytes())
    arm = spec["arm"]
    require(
        plan(arm, spec["binary"], spec["sha256"]) == spec
        and raw["plan_sha256"] == sha(seal)
        and 0 < raw["elapsed_s"] < spec["cap_s"],
        "plan",
    )
    require(set(raw["cases"]) == CASES.keys(), "coverage")
    return {k: inspect(arm, k, row) for k, row in raw["cases"].items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm", choices=["C", "X"])
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--audit", type=Path)
    args = parser.parse_args()
    if args.audit:
        print(json.dumps(audit(args.audit)))
        return
    begin = time.monotonic()
    path = args.output
    seal = path.with_suffix(".plan.json")
    binary = args.binary.resolve()
    spec = plan(args.arm, str(binary), sha(binary))
    require(not path.exists(), "new output")
    if args.dry_run:
        save(seal, spec)
        print(json.dumps(spec["estimate_s"]))
        return
    require(json.loads(seal.read_bytes()) == spec, "dry run first")
    raw = {"plan_sha256": sha(seal), "cases": {}}
    try:
        for case in CASES:
            with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
                data = raw["cases"][case] = {}
                session = Serial(args.arm, Path(tmp), data, case)
                asyncio.run(asyncio.wait_for(session.execute(binary), 3))
    finally:
        raw["elapsed_s"] = time.monotonic() - begin
        save(path, raw)
    print(json.dumps(audit(path)))


if __name__ == "__main__":
    main()
