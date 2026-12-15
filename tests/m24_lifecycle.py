"""P16 isolation and generation changes with a single independently gated origin."""

import argparse
import asyncio
import hashlib
import json
import os
import socket
import tempfile
import time
from pathlib import Path

IP = "127.0.0.1"
FIELDS = [
    "generation",
    "targets",
    "active_probes",
    "probes_total",
    "probe_failures_total",
    "probe_timeouts_total",
    "health_inherited_total",
    "health_down_total",
    "health_up_total",
    "upstream_header_timeout_total",
    "upstream_in_use",
    "upstream_waiting",
    "active_requests",
    "retired_generations",
    "upstream_open_connections",
    "reload_failure_total",
]
IDLE = (
    "active_probes",
    "upstream_in_use",
    "upstream_waiting",
    "active_requests",
    "retired_generations",
)
INVALID = [
    "0",
    "-1",
    "3600001",
    "18446744073709551616",
    '"500"',
    "500.0",
    "true",
    "no-path",
]
EXPECT = {
    "omitted": "M23 and M24 200ms general deadline, no headers: excluded in 130..380ms and 503",
    "tls": "TLS ClientHello and stalled handshake: 120ms connector beats 800ms probe in 60..350ms",
    "inverse": "400ms probe (375..600ms) succeeds within 800ms. Same delay for normal request gives 504 in 130..370ms under 200ms policy. Stale probe cannot lift exclusion",
    "pools": "same host:port, first pool 160ms expires twice, second returns at 400ms under 800ms. Slots 0 and downstream 503/200",
    "reload": "identical retains one exclusion, 160 to 600 alone resets. Invalid candidates leave generation intact",
    "cleanup": "three further probe cancellations at reload and one at shutdown. At each idle checkpoint no old lease, queue, probe, generation or transport. FD count within 2 of first idle value",
}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def settings(front, port, mode, limit=160):
    http = f'[server]\nhttp_listen="{IP}:{front}"\n'
    site = '[[site]]\nhost="isolate.test"\ntls="off"\n'
    if mode == "idle":
        return http + site + '[[site.route]]\nrespond={status=200, body="live"}\n'
    for name in ("a", "b") if mode == "pools" else ("a",):
        tls = mode == "tls"
        header = 1200 if mode == "pools" else 200
        interval = 50 if mode in ("pools", "inverse") else 5000
        deadline = limit if mode == "pools" and name == "a" else 800
        http += f'''[upstream.{name}]
targets=["{"https" if tls else "http"}://{IP}:{port}"]
health_path="/probe/{name}"
health_interval_ms={interval}
connect_timeout_ms={120 if tls else 1500}
header_timeout_ms={header}
max_in_flight=1
'''
        if mode != "omitted":
            http += f"health_timeout_ms={deadline}\n"
        site += f'[[site.route]]\npath="/{name}"\nupstream="{name}"\n'
    return http + site


class Fixture:
    def __init__(self, root, binary, data):
        self.root, self.binary, self.data = root, binary, data
        self.file = root / "kubio.toml"
        self.sock = root / ".kubio/kubio.toml.sock"
        self.calls = data["origin"] = []
        self.samples = data["samples"] = {}
        self.waiters = {}
        self.children = set()
        self.started = time.monotonic_ns()
        self.generation = 1
        self.child = None
        data.update(requests=[], commands=[], configs={}, errors=[])

    def now(self):
        return (time.monotonic_ns() - self.started) // 1000

    async def serve(self, reader, writer):
        task = asyncio.current_task()
        self.children.add(task)
        try:
            # No trust overrides. Leave the TLS handshake pending after ClientHello.
            first = await reader.readexactly(1)
            if first == b"\x16":
                path = "ClientHello"
            else:
                path = (await reader.readuntil(b"\r\n\r\n")).split()[1].decode("ascii")
            idx = len(self.calls)
            event = self.waiters[idx] = asyncio.Event()
            row = {
                "id": idx,
                "path": path,
                "generation": self.generation,
                "rx_us": self.now(),
            }
            self.calls.append(row)
            if path == "/b":
                event.set()
            # Observe peer cancellation before releasing the withheld response.
            while not event.is_set():
                try:
                    if not await asyncio.wait_for(reader.read(1), 0.004):
                        row["eof_us"] = self.now()
                        return
                except TimeoutError:
                    continue
            row["sent_us"] = self.now()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
            )
            await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        except (OSError, ValueError, IndexError) as exc:
            self.data["errors"].append(type(exc).__name__)
        finally:
            writer.close()
            self.children.discard(task)

    async def wait_call(self, path, n=0):
        async with asyncio.timeout(2):
            while True:
                matches = [
                    row
                    for row in self.calls
                    if row["generation"] == self.generation and row["path"] == path
                ]
                if len(matches) > n:
                    return matches[n]
                await asyncio.sleep(0.003)

    async def finish(self, row, delay=0):
        if delay:
            await asyncio.sleep(max(0, delay - (self.now() - row["rx_us"]) / 1e6))
        row["release_us"] = self.now()
        self.waiters[row["id"]].set()

    async def request(self, path):
        row = {"path": path, "start_us": self.now(), "generation": self.generation}
        self.data["requests"].append(row)
        rd, wr = await asyncio.open_connection(IP, self.front)
        try:
            wr.write(
                f"GET {path} HTTP/1.1\r\nHost: isolate.test\r\nConnection: close\r\n\r\n".encode()
            )
            await wr.drain()
            raw = await rd.read()
            row.update(status=int(raw.split()[1]), end_us=self.now())
        finally:
            wr.close()
            await wr.wait_closed()

    async def control(self, verb):
        rd, wr = await asyncio.open_unix_connection(self.sock)
        try:
            wr.write((verb + "\n").encode())
            await wr.drain()
            require(await rd.readline() == b"OK\n", verb)
            return await rd.read()
        finally:
            wr.close()
            await wr.wait_closed()

    async def sample(self, label, **expected):
        async with asyncio.timeout(2):
            while True:
                require(self.child.returncode is None, "unexpected shutdown")
                if self.sock.exists():
                    status = json.loads(await self.control("status"))
                    if status["generation"] == self.generation and all(
                        status[k] == v for k, v in expected.items()
                    ):
                        row = {k: status[k] for k in FIELDS if k in status}
                        row.update(
                            us=self.now(),
                            fd=len(os.listdir(f"/proc/{self.child.pid}/fd")),
                        )
                        self.samples[label] = row
                        return
                await asyncio.sleep(0.004)

    async def cli(self, verb, valid):
        p = await asyncio.create_subprocess_exec(
            self.binary,
            verb,
            "-c",
            self.file,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await p.communicate()
        require(p.returncode == int(not valid), f"unexpected {verb} exit")
        self.data["commands"].append(
            {
                "verb": verb,
                "exit": p.returncode,
                "at_us": self.now(),
                "config": digest(self.file),
                "field_error": b"health_timeout_ms" in err,
            }
        )

    def write(self, text):
        self.file.write_text(text)
        self.data["configs"][digest(self.file)] = text

    async def change(self, text):
        self.write(text)
        await self.cli("check", True)
        self.generation += 1
        await self.cli("reload", True)

    async def idle(self, label):
        await self.sample(label, upstream_open_connections=0, **dict.fromkeys(IDLE, 0))

    async def inverse(self):
        first = await self.wait_call("/probe/a")
        await self.finish(first, 0.4)
        await self.sample("probe-success", active_probes=0)
        stale = await self.wait_call("/probe/a", 1)
        request = asyncio.create_task(self.request("/a"))
        ordinary = await self.wait_call("/a")
        normal_release = asyncio.create_task(self.finish(ordinary, 0.4))
        await request
        await self.sample("passive-down", targets=[[False]])
        await self.finish(stale, 0.4)
        await normal_release
        third = await self.wait_call("/probe/a", 2)
        await self.sample("stale-success", targets=[[False]])
        await self.finish(third)
        await self.sample("recovered", targets=[[True]])

    async def pools(self):
        a = await self.wait_call("/probe/a")
        b = await self.wait_call("/probe/b")
        await self.sample("busy", active_probes=2)
        await self.sample("a-down", targets=[[False], [True]], probe_timeouts_total=1)
        await self.request("/a")
        await self.request("/b")
        await self.sample("repeated", probe_timeouts_total=2)
        self.data["streak"] = [
            l
            for l in (await self.control("metrics")).decode().splitlines()
            if l.startswith("kubio_target_consecutive_probe_failures{")
        ]
        await self.finish(b, 0.4)
        await self.wait_call("/probe/a", 2)
        await self.wait_call("/probe/b", 1)
        await self.sample("b-success", active_probes=2)
        await self.change(self.config("pools"))
        await self.wait_call("/probe/a")
        await self.wait_call("/probe/b")
        await self.sample("inherited", active_probes=2, retired_generations=0)
        await self.change(self.config("pools", 600))
        await self.wait_call("/probe/a")
        await self.wait_call("/probe/b")
        await self.sample("changed", active_probes=2, retired_generations=0)
        require("eof_us" in a, "no probe cancellation")
        await self.change(self.config("idle"))
        await self.idle("idle0")
        for value in INVALID:
            text = self.config("pools", value)
            if value == "no-path":
                text = self.config("pools", 500).replace('health_path="/probe/a"\n', "")
            self.write(text)
            await self.cli("check", False)
            await self.cli("reload", False)
        await self.request("/a")
        await self.idle("rejected")
        for i in range(1, 5):
            await self.change(self.config("pools", 600))
            await self.wait_call("/probe/a")
            await self.wait_call("/probe/b")
            await self.sample(f"pending{i}", active_probes=2, retired_generations=0)
            if i < 4:
                await self.change(self.config("idle"))
                await self.idle(f"idle{i}")

    def config(self, mode, limit=160):
        return settings(self.front, self.origin, mode, limit)

    async def run(self, mode):
        server = await asyncio.start_server(self.serve, IP, 0)
        async with server:
            self.origin = server.sockets[0].getsockname()[1]
            with socket.socket() as hold:
                hold.bind((IP, 0))
                self.front = hold.getsockname()[1]
            self.data.update(front=self.front, origin_port=self.origin)
            self.write(self.config(mode))
            await self.cli("check", True)
            self.child = await asyncio.create_subprocess_exec(
                self.binary,
                "run",
                "-c",
                self.file,
                stderr=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
            )
            try:
                if mode in ("tls", "omitted"):
                    await self.wait_call("ClientHello" if mode == "tls" else "/probe/a")
                    await self.sample("down", targets=[[False]], active_probes=0)
                    await self.request("/a")
                elif mode == "inverse":
                    await self.inverse()
                else:
                    await self.pools()
            finally:
                self.data["stop_us"] = self.now()
                if self.child.returncode is None:
                    self.child.terminate()
                try:
                    await asyncio.wait_for(self.child.wait(), 2)
                except TimeoutError:
                    self.child.kill()
                    await self.child.wait()
                self.data.update(
                    exit=self.child.returncode,
                    stop_end_us=self.now(),
                    socket_removed=not self.sock.exists(),
                )
                if self.children:
                    await asyncio.wait_for(asyncio.gather(*self.children), 1)


def audit(runs):
    values = {}
    for name, row in runs.items():
        mode = name.split("-")[0]
        calls, samples, req = row["origin"], row["samples"], row["requests"]
        require(
            row["exit"] == 0 and row["socket_removed"] and not row["errors"], "shutdown"
        )
        require(
            all("eof_us" in call or "sent_us" in call for call in calls), "hanging peer"
        )
        require(
            all(
                hashlib.sha256(text.encode()).hexdigest() == key
                for key, text in row["configs"].items()
            ),
            "config",
        )
        config = settings(row["front"], row["origin_port"], mode)
        require(
            row["configs"][row["commands"][0]["config"]] == config, "initial config"
        )
        if mode in ("omitted", "tls"):
            down = samples["down"]
            elapsed = (down["us"] - calls[0]["rx_us"]) / 1000
            low, high = (60, 350) if mode == "tls" else (130, 380)
            require(
                len(calls) == 1
                and low <= elapsed <= high
                and down["targets"] == [[False]]
                and down["probe_failures_total"] == down["health_down_total"] == 1
                and down.get("probe_timeouts_total", 0) == 0
                and req[0]["status"] == 503
                and all(not down[k] for k in IDLE),
                name,
            )
            values[name] = elapsed
        elif mode == "inverse":
            first, stale, ordinary, fresh = calls[:4]
            probe = (first["sent_us"] - first["rx_us"]) / 1000
            normal = (req[0]["end_us"] - req[0]["start_us"]) / 1000
            require(
                [c["path"] for c in calls].count("/a") == 1
                and ordinary["path"] == "/a"
                and ordinary["eof_us"] < ordinary["release_us"]
                and 375000 <= ordinary["release_us"] - ordinary["rx_us"] <= 600000
                and req[0]["status"] == 504
                and 130 <= normal <= 370
                and 375 <= probe <= 600,
                "reverse",
            )
            require(
                stale["rx_us"]
                < ordinary["rx_us"]
                < samples["passive-down"]["us"]
                < stale["sent_us"]
                < fresh["rx_us"]
                <= samples["stale-success"]["us"]
                < fresh["sent_us"],
                "race order",
            )
            last = samples["recovered"]
            require(
                samples["probe-success"]["targets"] == last["targets"] == [[True]]
                and samples["stale-success"]["targets"] == [[False]]
                and last["probe_failures_total"] == 0
                and last["health_up_total"]
                == last["health_down_total"]
                == last["upstream_header_timeout_total"]
                == 1,
                "race",
            )
            values[name] = {"normal_ms": normal, "probe_ms": probe}
        else:
            require(
                [r["status"] for r in req] == [503, 200, 200]
                and [c["path"] for c in calls if not c["path"].startswith("/probe/")]
                == ["/b"],
                "pool isolation",
            )
            require(
                samples["busy"]["upstream_in_use"] == 0
                and samples["busy"]["active_probes"] == 2,
                "admission",
            )
            require(
                samples["b-success"]["targets"]
                == samples["inherited"]["targets"]
                == [[False], [True]]
                and samples["changed"]["targets"] == [[True], [True]],
                "inheritance",
            )
            require(
                samples["inherited"]["generation"] == 2
                and samples["changed"]["generation"] == 3
                and samples["changed"]["health_inherited_total"] == 1,
                "generation",
            )
            require(
                row["streak"]
                == [
                    f'kubio_target_consecutive_probe_failures{{pool="{i}",target="0"}} {v}'
                    for i, v in enumerate([2, 0])
                ],
                "streak",
            )

            def active_config(budget, row=row):
                return settings(row["front"], row["origin_port"], "pools", budget)

            changes = [
                row["configs"][c["config"]]
                for c in row["commands"]
                if c["verb"] == "reload" and c["exit"] == 0
            ]
            idle = settings(row["front"], row["origin_port"], "idle")
            require(
                changes
                == [config, active_config(600), idle]
                + [active_config(600), idle] * 3
                + [active_config(600)],
                "reload sequence",
            )
            bad = [c for c in row["commands"] if c["exit"]]
            for value, check, reload in zip(INVALID, bad[::2], bad[1::2], strict=True):
                invalid = (
                    active_config(value)
                    if value != "no-path"
                    else active_config(500).replace('health_path="/probe/a"\n', "")
                )
                require(
                    check["config"] == reload["config"]
                    and row["configs"][check["config"]] == invalid
                    and check["field_error"],
                    "validation context",
                )
            require(
                [c["verb"] for c in bad] == ["check", "reload"] * len(INVALID)
                and samples["rejected"]["generation"] == 4
                and samples["rejected"]["reload_failure_total"] == len(INVALID),
                "invalid reload",
            )
            for label in ("idle0", "idle1", "idle2", "idle3", "rejected", "pending4"):
                s = samples[label]
                require(
                    s["probe_failures_total"] == s["probe_timeouts_total"] == 2
                    and s["health_down_total"] == 1,
                    "cancel counted as failure",
                )
                if label != "pending4":
                    require(
                        not s["upstream_open_connections"]
                        and all(not s[k] for k in IDLE),
                        "idle",
                    )
                    require(abs(s["fd"] - samples["idle0"]["fd"]) <= 2, "fd growth")
            final = samples["pending4"]
            stopped = [c for c in calls if c["generation"] == final["generation"]]
            require(
                len(stopped) == 2
                and all(c["rx_us"] < row["stop_us"] <= c["eof_us"] for c in stopped)
                and final["active_probes"] == 2
                and row["stop_end_us"] - row["stop_us"] < 600000,
                "stop",
            )
            values[name] = {
                "idle_fd": [samples[f"idle{i}"]["fd"] for i in range(4)],
                "failures": final["probe_failures_total"],
                "transitions": final["health_down_total"],
                "generations": final["generation"],
                "rejected": len(INVALID),
                "stop_ms": (row["stop_end_us"] - row["stop_us"]) / 1000,
            }
    return values


MODES = ("omitted-old", "omitted-new", "tls", "inverse", "pools")


def plan():
    return {
        "modes": list(MODES),
        "expectations": EXPECT,
        "invalid": INVALID,
        "cap_s": 30,
        "estimate_s": {"setup": 3, "warmup": 0, "gated_requests": 12, "cleanup": 3},
    }


def main():
    begin = time.monotonic()
    p = argparse.ArgumentParser()
    p.add_argument("--output", type=Path)
    p.add_argument("--audit", type=Path)
    p.add_argument("--old", type=Path)
    p.add_argument("--kubio", type=Path)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    path = a.audit or a.output
    seal = path.with_suffix(".plan.json")
    if not a.audit:
        binaries = {"old": a.old, "X": a.kubio}
        spec = plan() | {
            "sha256": {k: digest(v) for k, v in binaries.items()},
            "source": digest(Path(__file__)),
        }
        require(not path.exists(), "new destination")
        if a.dry_run:
            with seal.open("x") as f:
                json.dump(spec, f, indent=2)
            return
        require(json.loads(seal.read_bytes()) == spec, "dry-run first")
        raw = {"runs": {}, "plan_sha256": digest(seal)}
        try:
            for name in MODES:
                with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
                    arm = "old" if name.endswith("-old") else "X"
                    data = raw["runs"][name] = {}
                    session = Fixture(Path(tmp), binaries[arm], data)
                    asyncio.run(asyncio.wait_for(session.run(name.split("-")[0]), 4))
        finally:
            raw["elapsed_s"] = time.monotonic() - begin
            with path.open("x") as f:
                json.dump(raw, f, indent=2)
    raw = json.loads(path.read_bytes())
    saved = json.loads(seal.read_bytes())
    require(
        saved["source"] == digest(Path(__file__))
        and saved["cap_s"] == 30
        and all(saved[k] == v for k, v in plan().items())
        and raw["plan_sha256"] == digest(seal)
        and 0 < raw["elapsed_s"] < 30
        and list(raw["runs"]) == list(MODES),
        "plan",
    )
    print(json.dumps(audit(raw["runs"])))


if __name__ == "__main__":
    main()
