"""P16 real loopback comparison. No Caddy admin server. See --help."""

import argparse
import asyncio
import hashlib
import http.client
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from m24_deadline_audit import audit, require

IP = "127.0.0.1"
HOST = "probe.test"
C_SHA = "a563843e11cbce39c557bd429ebb787d56f49d51d9bbb3292cd9b36b37a60cdf"
LIMIT = 55
PERIOD_MS = 50
TIMEOUT_MS = 500
LATE_US = 780_000
STALLED = ("slow", "silent", "body")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def describe(files):
    require(sha(files["C"]) == C_SHA, "expected Caddy 2.11.9")
    return {
        "schema": "m24-deadline-1",
        "cap_s": LIMIT,
        "estimate_s": {"setup": 4, "warmup": 1, "exercise": 33, "cleanup": 5},
        "sha256": {k: sha(v) for k, v in files.items()},
        "sources": {f.name: sha(f) for f in sources()},
        "interval_ms": PERIOD_MS,
        "timeout_ms": TIMEOUT_MS,
        "late_us": LATE_US,
        "expectations": {
            "control": "two quick 200s each, round robin, no request permits used by probes",
            "cycles": "3 A header holds. Observe 2+ deadline closures each, B only, restore both",
            "timing": "400..750 ms from receipt to peer close and failure observation. Cutover before late write",
            "request": "held A GET once per cycle lasts >500 and <4000 ms, succeeds after exclusion",
            "recovery": "observe first and settled A return within 2 s, allow overlapping Caddy probes to finish",
            "body": "recover and route A on 200 before deferred body. Record closure independently",
            "faults": "302 no follow, 503, EOF, silence and refusal exclude A, only silence hits deadline",
            "full": "both down gives 503, then B only, then both recover",
            "metrics": "Kubio one in-flight check per target, failures distinct from transitions, no leaked permits",
        },
    }


def sources():
    return [Path(__file__), Path(__file__).with_name("m24_deadline_audit.py")]


def config(arm, ports):
    front, a, b = [f"{IP}:{ports[k]}" for k in ("front", "A", "B")]
    if arm == "C":
        # Structured event log gives a local observation of active transitions.
        # Reverse proxy Prometheus health gauges update only every 10 seconds.
        return f"""{{
    debug
    admin off
    persist_config off
    auto_https off
}}
http://{HOST}:{ports["front"]} {{
    bind {IP}
    reverse_proxy {a} {b} {{
        lb_policy round_robin
        health_uri /health
        health_interval {PERIOD_MS}ms
        health_timeout {TIMEOUT_MS}ms
        header_up Host {{upstream_hostport}}
    }}
}}
"""
    return f"""[server]
http_listen = "{front}"

[upstream.pool]
targets = ["http://{a}", "http://{b}"]
balance = "round_robin"
health_path = "/health"
health_interval_ms = {PERIOD_MS}
health_timeout_ms = {TIMEOUT_MS}
header_timeout_ms = 4000

[[site]]
host = "{HOST}"
tls = "off"
[[site.route]]
upstream = "pool"
"""


class Trial:
    def __init__(self, arm, folder, data):
        self.arm, self.folder, self.data = arm, folder, data
        self.start = time.monotonic_ns()
        self.mode = dict.fromkeys("AB", "fast")
        self.state = dict.fromkeys("AB", True)
        self.children = set()
        self.data.update(
            origins=[],
            clients=[],
            phases={},
            snapshots={},
            events=[],
            errors=[],
            ports={},
        )
        self.enter("ready")
        self.release = asyncio.Event()

    def now(self):
        return (time.monotonic_ns() - self.start) // 1000

    def enter(self, name, **modes):
        self.phase = name
        self.mode.update(modes)
        self.data["phases"][name] = {"us": self.now(), **self.mode}

    def probes(self, phase, name="A"):
        return [
            r
            for r in self.data["origins"]
            if r["phase"] == phase and r["target"] == name and r["id"] == 0
        ]

    async def wait(self, condition, what, bound=2):
        end = self.now() + bound * 1e6
        while not condition():
            require(self.now() < end, what)
            require(not self.data["errors"], "origin error")
            await asyncio.sleep(0.004)

    async def hold(self, reader, writer, row, reply):
        # Observe EOF separately from application write success. The kernel may
        # accept a late write to a disconnected client, which proves no delivery.
        try:
            async with asyncio.timeout(1.5):
                require(not await reader.read(1), "unexpected bytes after request")
        except ConnectionError:
            pass
        row["peer_close_us"] = self.now()
        if reply:
            await asyncio.sleep(max(0, (row["rx_us"] + LATE_US - self.now()) / 1e6))
            row["late_us"] = self.now()
            try:
                writer.write(reply)
                await writer.drain()
                row["late_write"] = "queued"
            except ConnectionError:
                row["late_write"] = "error"

    async def origin(self, name, reader, writer):
        task = asyncio.current_task()
        self.children.add(task)
        accept = self.now()
        row = None
        try:
            async with asyncio.timeout(5):
                request = await reader.readuntil(b"\r\n\r\n")
                method, path, _ = request.split(b" ", 2)
                require(method == b"GET", "bad method")
                # No other path is valid, including a followed /redirected probe.
                number = 0 if path == b"/health" else int(path.removeprefix(b"/req/"))
                mode = "request" if number else self.mode[name]
                row = {
                    "accept_us": accept,
                    "rx_us": self.now(),
                    "target": name,
                    "phase": self.phase,
                    "id": number,
                    "mode": mode,
                }
                self.data["origins"].append(row)
                if mode == "eof":
                    return
                if number and name == "A" and self.phase.startswith("held"):
                    await self.release.wait()
                code = {"redirect": 302, "error": 503}.get(mode, 200)
                extra = "Location: /redirected\r\n" if code == 302 else ""
                header = f"HTTP/1.1 {code} test\r\nContent-Length: 1\r\n{extra}Connection: close\r\n\r\n".encode()
                body = name.encode()
                if mode in ("slow", "silent"):
                    await self.hold(
                        reader, writer, row, header + body if mode == "slow" else b""
                    )
                else:
                    row.update(header_us=self.now(), status=code)
                    writer.write(header + (b"" if mode == "body" else body))
                    await writer.drain()
                    if mode == "body":
                        await self.hold(reader, writer, row, body)
        except Exception as exc:  # noqa: BLE001 - preserve failures, no raw incoming data
            self.data["errors"].append([name, self.phase, type(exc).__name__])
        finally:
            if row is not None:
                row["close_us"] = self.now()
            writer.close()
            self.children.discard(task)

    async def logs(self, proc):
        async for line in proc.stderr:
            if self.arm != "C" or b'"event"' not in line:
                continue
            message = json.loads(line)
            name = message.get("name")
            if message.get("msg") == "event" and name in ("healthy", "unhealthy"):
                host = message["data"]["host"]
                key = next(
                    t for t in "AB" if host.endswith(":" + str(self.data["ports"][t]))
                )
                self.state[key] = name == "healthy"
                self.data["events"].append(
                    {"us": self.now(), "target": key, "healthy": self.state[key]}
                )

    async def status(self):
        if self.arm == "C":
            return {"targets": [list(self.state.values())]}
        reader, writer = await asyncio.open_unix_connection(
            self.folder / ".kubio/kubio.toml.sock"
        )
        try:
            writer.write(b"status\n")
            require(await reader.readline() == b"OK\n", "status")
            response = json.loads(await reader.readline())
            return {
                key: response[key]
                for key in (
                    "generation",
                    "targets",
                    "active_probes",
                    "probes_total",
                    "probe_failures_total",
                    "probe_timeouts_total",
                    "health_up_total",
                    "health_down_total",
                    "upstream_in_use",
                    "upstream_waiting",
                )
            }
        finally:
            writer.close()
            await writer.wait_closed()

    async def observe(self, label, expected, bound=2):
        start = self.now()
        while True:
            state = await self.status()
            if state["targets"] == [[key in expected for key in "AB"]]:
                self.data["snapshots"][label] = {"us": self.now(), **state}
                return
            require(self.now() - start < bound * 1e6, f"{label} health observation")
            await asyncio.sleep(0.006)

    def client(self, number):
        conn = http.client.HTTPConnection(IP, self.data["ports"]["front"], timeout=4.5)
        try:
            conn.request("GET", f"/req/{number}", headers={"Host": HOST})
            res = conn.getresponse()
            body = res.read(4096)
            return res.status, body.decode() if res.status == 200 else ""
        finally:
            conn.close()

    async def send(self, label):
        number = 1 + len(self.data["clients"])
        row = {"id": number, "label": label, "start_us": self.now()}
        self.data["clients"].append(row)
        status, origin = await asyncio.to_thread(self.client, number)
        row.update(status=status, target=origin, end_us=self.now())

    async def routes(self, label):
        for _ in range(4):
            await self.send(label)

    async def recovery(self, prior, label):
        self.enter(label, A="fast")
        await self.wait(lambda: self.probes(label), "healthy probe arrival")
        await self.observe(label + "-first", "AB")
        # Older Caddy probes can complete after the first recovery. Require
        # another pair of fresh 200 responses after all old exchanges ended.
        await self.wait(
            lambda: all("close_us" in row for row in self.probes(prior)),
            "stalled exchanges closed",
        )
        cutoff = self.now()
        await self.wait(
            lambda: sum(row["rx_us"] > cutoff for row in self.probes(label)) >= 2,
            "fresh successes",
        )
        await self.observe(label, "AB")
        await self.routes(label)

    async def cycle(self, i):
        prefix = f"slow{i}"
        self.enter(f"held{i}")
        self.release.clear()
        for _ in range(2):
            task = asyncio.create_task(self.send(f"held{i}"))
            await self.wait(
                lambda task=task: (
                    task.done()
                    or any(
                        r["phase"] == self.phase and r["target"] == "A" and r["id"]
                        for r in self.data["origins"]
                    )
                ),
                "held request",
            )
            if not task.done():
                break
            await task
        try:
            await self.observe(prefix + "-before", "AB")
            self.enter(prefix, A="slow")
            await self.wait(lambda: self.probes(prefix), "withheld health header")
            first = self.probes(prefix)[0]
            await self.wait(
                lambda: self.now() - first["rx_us"] >= 360_000, "before deadline"
            )
            await self.routes(prefix + "-before")
            await self.observe(prefix, "B")
            await self.routes(prefix)
            await self.wait(lambda: "late_us" in first, "late write")
            await self.observe(prefix + "-late", "B")
            await self.routes(prefix + "-late")
        finally:
            self.release.set()
            await task
        await self.wait(
            lambda: sum("peer_close_us" in p for p in self.probes(prefix)) >= 2,
            "repeat deadline",
        )
        await self.observe(prefix + "-repeat", "B")
        await self.recovery(prefix, f"back{i}")

    async def exercise(self):
        await self.wait(
            lambda: all(len(self.probes("ready", n)) >= 2 for n in "AB"), "startup", 3
        )
        await self.observe("ready", "AB")
        await self.routes("ready")
        for i in range(1, 4):
            await self.cycle(i)
        for phase in ("redirect", "error", "eof", "silent"):
            self.enter(phase, A=phase)
            await self.wait(lambda phase=phase: self.probes(phase), phase)
            await self.observe(phase, "B")
            await self.routes(phase)
            if phase == "error":
                self.enter("body", A="body")
                await self.wait(lambda: self.probes("body"), "initial body headers")
                await self.observe("body", "AB")
                await self.routes("body")
                await self.wait(
                    lambda: "late_us" in self.probes("body")[0], "deferred body"
                )
                await self.observe("body-late", "AB")
                await self.routes("body-late")
                phase = "body"
            await self.recovery(phase, phase + "-back")
        self.enter("all", A="error", B="error")
        await self.observe("all", "")
        await self.routes("all")
        self.enter("only", B="fast")
        await self.observe("only", "B")
        await self.routes("only")
        await self.recovery("only", "restored")

    async def run(self, binary):
        servers = {}
        proc = log = None
        try:
            for name in "AB":
                servers[name] = await asyncio.start_server(
                    lambda r, w, n=name: self.origin(n, r, w), IP, 0
                )
                self.data["ports"][name] = servers[name].sockets[0].getsockname()[1]
            front = await asyncio.start_server(lambda r, w: w.close(), IP, 0)
            self.data["ports"]["front"] = front.sockets[0].getsockname()[1]
            front.close()
            await front.wait_closed()
            self.data["config"] = config(self.arm, self.data["ports"])
            caddy = self.arm == "C"
            path = self.folder / ("Caddyfile" if caddy else "kubio.toml")
            path.write_text(self.data["config"])
            env = dict(
                os.environ,
                HOME=str(self.folder),
                XDG_CONFIG_HOME=str(self.folder),
                XDG_DATA_HOME=str(self.folder),
                NO_PROXY="*",
                no_proxy="*",
            )
            args = ["--config" if caddy else "-c", path.name]
            result = await asyncio.to_thread(
                subprocess.run,
                [binary, "adapt" if caddy else "check", *args],
                cwd=self.folder,
                env=env,
                capture_output=True,
                timeout=3,
                check=False,
            )
            self.data["check_exit"] = result.returncode
            require(result.returncode == 0, "server configuration")
            proc = await asyncio.create_subprocess_exec(
                binary,
                "run",
                *args,
                cwd=self.folder,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            log = asyncio.create_task(self.logs(proc))
            await self.exercise()
            self.enter("refused", A="refused")
            servers["A"].close()
            await servers["A"].wait_closed()
            try:
                _, unused = await asyncio.open_connection(IP, self.data["ports"]["A"])
            except ConnectionRefusedError:
                self.data["refused_us"] = self.now()
            else:
                unused.close()
                raise ValueError("unexpectedly reachable")
            await self.observe("refused", "B")
            await self.routes("refused")
        finally:
            self.release.set()
            if proc:
                if proc.returncode is None:
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 3)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
                self.data["exit"] = proc.returncode
            for server in servers.values():
                server.close()
                await server.wait_closed()
            if self.children:
                await asyncio.gather(*self.children)
            if log:
                await log


def save(path, data):
    with path.open("x") as f:
        json.dump(data, f, separators=(",", ":"), allow_nan=False)
        f.write("\n")


def replay(output):
    plan = json.loads(output.with_suffix(".plan.json").read_bytes())
    data = json.loads(output.read_bytes())
    require(
        plan["schema"] == "m24-deadline-1" and plan["sha256"]["C"] == C_SHA, "reference"
    )
    require(plan["sources"] == {f.name: sha(f) for f in sources()}, "script drift")
    require(
        data["plan_sha256"] == sha(output.with_suffix(".plan.json"))
        and 0 < plan["dry_s"] < data["elapsed_s"] <= plan["cap_s"] == LIMIT,
        "plan or time",
    )
    for arm in "CX":
        raw = data["runs"][arm]
        require(raw["config"] == config(arm, raw["ports"]), "server input")
    report = audit(data["runs"])
    require(data["summary"] == report, "stale summary")
    print(json.dumps(report, indent=2))


def main():
    start = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubio", type=Path)
    parser.add_argument("--caddy", type=Path, default=Path("/usr/bin/caddy"))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--audit", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.audit:
        return replay(args.audit)
    require(args.kubio and not args.output.exists(), "new output required")
    files = {"C": args.caddy.resolve(), "X": args.kubio.resolve()}
    plan = describe(files)
    seal = args.output.with_suffix(".plan.json")
    if args.dry_run:
        plan["dry_s"] = time.monotonic() - start
        save(seal, plan)
        print(json.dumps(plan, indent=2))
        return
    old = json.loads(seal.read_bytes())
    plan["dry_s"] = old["dry_s"]
    require(old == plan, "missing dry run or changed inputs")
    result = {"plan_sha256": sha(seal), "runs": {}}
    try:
        for arm in "CX":
            with tempfile.TemporaryDirectory(
                dir=os.environ["KUBIO_WORK"], prefix="p16."
            ) as tmp:
                raw = result["runs"][arm] = {}
                remaining = LIMIT - 6 - plan["dry_s"] - (time.monotonic() - start)
                asyncio.run(
                    asyncio.wait_for(
                        Trial(arm, Path(tmp), raw).run(files[arm]), remaining
                    )
                )
        result["summary"] = audit(result["runs"])
    finally:
        result["elapsed_s"] = time.monotonic() - start + plan["dry_s"]
        save(args.output, result)
    replay(args.output)


if __name__ == "__main__":
    main()
