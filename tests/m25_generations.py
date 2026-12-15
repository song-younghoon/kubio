"""Drive policy replacement and stale probes via gated HTTP completions."""

import asyncio
import hashlib
import json
import os
import tempfile
from pathlib import Path

import m24_lifecycle as prior
from m24_lifecycle import IP, Fixture, require
from m25_trial import trial

BASE = {
    "passes": 3,
    "fails": 2,
    "method": '"GET"',
    "status": '"200"',
    "headers": '{ X-Probe="one" }',
}
CHANGES = [
    ("passes", 2),
    ("fails", 3),
    ("method", '"HEAD"'),
    ("status", '"2xx"'),
    ("headers", '{ X-Probe="two" }'),
]
INVALID = {
    "passes": ["0", "-1", "65536", "18446744073709551616", "1.5", '"1"', "true"],
    "fails": ["0", "-1", "65536", "18446744073709551616", "1.5", '"2"', "false"],
    "method": ['"POST"', '"get"', '"HEAD "', "123"],
    "status": ['"1xx"', '"101"', '"600"', '"2XX"', '"20x"', '"200,204"', "200"],
    "headers": [
        "{}",
        '{ X-Probe="a", x-probe="b" }',
        '{ X-Health=["a","b"] }',
        '{ "bad field"="bad" }',
        *[
            "{ X-Probe=" + json.dumps(s) + " }"
            for s in ("", " a", "a,b", "a\r\nb", "{uri}", "$SECRET", "z" * 257)
        ],
        *[
            "{ " + name + '="sensitive-marker" }'
            for name in (
                "Host",
                "Content-Length",
                "Transfer-Encoding",
                "Connection",
                "TE",
                "X-Forwarded-For",
                "Authorization",
                "Cookie",
                "Proxy-Authorization",
                "X-Api-Key",
                "Upgrade",
            )
        ],
    ],
}
PLAN = {
    "cap_s": 27,
    "estimate_s": {"prepare": 1, "tests": 12, "cleanup": 2},
    "stale": "Two user requests are in flight. Each 503 invalidates a held 200 probe, including one begun while excluded with 1 pass. Need 3 fresh passes.",
    "mixed": "Timeout followed by unexpected status counts twice but excludes once. Reload after one pass and another pending check. Inherit only exclusion for the identical configuration.",
    "policy": "Change one field per generation. Start eligible, drive to exclusion, one partial pass then cancel pending. All transitions checked by status, metrics and origin requests.",
    "cleanup": "Invalid check/reload pairs keep idle generation. Verify dual-pool progress and two EOFs on stop, 0 retired/permits/queues at rest, FD spread <=2 across idle points.",
    "changes": [list(row) for row in CHANGES],
    "invalid": {k: len(v) + 1 for k, v in INVALID.items()},
}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def config(front, port, fields, *, dual=False, missing=False):
    result = f'[server]\nhttp_listen="{IP}:{front}"\n'
    routes = '[[site]]\nhost="isolate.test"\ntls="off"\n'
    for pool in "ab" if dual else "a":
        result += f'[upstream.{pool}]\ntargets=["http://{IP}:{port}"]\nhealth_interval_ms=65\nheader_timeout_ms=2500\n'
        if not missing:
            result += f'health_path="/probe/{pool}"\nhealth_timeout_ms=250\n'
        for name, value in fields.items():
            result += f"health_{name}={value}\n"
        routes += f'[[site.route]]\npath_prefix="/{pool}"\nupstream="{pool}"\n'
    return result + routes


def invalid(front, port):
    for k, values in INVALID.items():
        for value in values:
            yield k, config(front, port, BASE | {k: value})
        yield k, config(front, port, {k: BASE[k]}, missing=True)


class Drive(Fixture):
    def config(self, mode, limit=160):
        return config(self.front, self.origin, BASE)

    async def serve(self, rd, wr):
        task = asyncio.current_task()
        self.children.add(task)
        try:
            raw = await rd.readuntil(b"\r\n\r\n")
            method, path = raw.decode().split()[:2]
            pos = len(self.calls)
            row = {
                "id": pos,
                "path": path,
                "method": method,
                "generation": self.generation,
                "rx_us": self.now(),
            }
            self.calls.append(row)
            event = self.waiters[pos] = asyncio.Event()
            while not event.is_set():
                try:
                    if not await asyncio.wait_for(rd.read(1), 0.003):
                        row["eof_us"] = self.now()
                        return
                except TimeoutError:
                    continue
            row["sent_us"] = self.now()
            wr.write(
                f"HTTP/1.1 {row['status']} reply\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode()
            )
            await wr.drain()
        except Exception as exc:  # noqa: BLE001
            self.data["errors"].append(type(exc).__name__)
        finally:
            wr.close()
            self.children.discard(task)

    async def cli(self, verb, valid):
        p = await asyncio.create_subprocess_exec(
            self.binary,
            verb,
            "-c",
            self.file,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await p.communicate()
        require(
            p.returncode == int(not valid) and b"sensitive-marker" not in err + out,
            "CLI or redaction",
        )
        if not valid:
            require(
                ("health_" + self.key).encode() in err + out,
                "missing field " + self.key,
            )
        self.data["commands"].append(
            {
                "config": prior.digest(self.file),
                "verb": verb,
                "exit": p.returncode,
                "field": None if valid else self.key,
                "us": self.now(),
            }
        )

    async def state(self, label):
        async with asyncio.timeout(2):
            while True:
                raw = await self.control("status")
                require(
                    b"sensitive-marker" not in raw and b"health_headers" not in raw,
                    "status leak",
                )
                s = json.loads(raw)
                if s["generation"] == self.generation and s["retired_generations"] == 0:
                    break
                await asyncio.sleep(0.005)
        self.samples[label] = {k: s[k] for k in prior.FIELDS + ["probe_policies"]}
        self.samples[label].update(
            fd=len(os.listdir(f"/proc/{self.child.pid}/fd")), us=self.now()
        )

    async def answer(self, row, status):
        row["status"] = status
        await self.finish(row)

    async def advance(self, status, label):
        row = self.current
        if status:
            await self.answer(row, status)
        self.i += 1
        self.current = await self.wait_call("/probe/a", self.i)
        await self.state(label)

    async def user(self, label, reachable):
        path = "/a/" + label
        if reachable:
            task = asyncio.create_task(self.request(path))
            await self.answer(await self.wait_call(path), 200)
            await task
        else:
            await self.request(path)

    async def pools(self):
        self.i = 0
        self.current = await self.wait_call("/probe/a")
        users = []
        for i in range(2):
            path = f"/a/held{i}"
            task = asyncio.create_task(self.request(path))
            users.append((task, await self.wait_call(path)))
        for i, (task, call) in enumerate(users):
            await self.answer(call, 503)
            await task
            await self.state(f"passive{i}")
            await self.advance(200, f"stale{i}")
            await self.advance(200, f"pass{i}")
        await self.advance(200, "pass2")
        await self.user("early", False)
        await self.advance(200, "recovered")
        await self.user("ready", True)
        await self.advance(None, "timeout")
        await self.advance(503, "mixed")
        await self.user("excluded", False)
        await self.advance(200, "partial")
        fields = BASE.copy()
        for key, value in [("passes", 3), *CHANGES]:
            fields[key] = value
            await self.change(config(self.front, self.origin, fields))
            self.i = 0
            self.current = await self.wait_call("/probe/a")
            g = self.generation
            await self.state(f"start{g}")
            if g == 2:
                for i in range(1, 4):
                    await self.advance(200, f"inherited{i}")
                    await self.user(f"inherited{i}", i == 3)
            else:
                await self.user(f"new{g}", True)
            for i in range(fields["fails"]):
                await self.advance(503, f"fail{g}-{i}")
            await self.advance(200, f"partial{g}")
            await self.user(f"partial{g}", False)
        idle = prior.settings(self.front, self.origin, "idle")
        await self.change(idle)
        await self.idle("rest")
        for key, bad in invalid(self.front, self.origin):
            self.key = key
            self.file.write_text(bad)
            await self.cli("check", False)
            await self.cli("reload", False)
        await self.idle("after")
        await self.request("/a/idle")
        await self.change(config(self.front, self.origin, BASE, dual=True))
        await self.wait_call("/probe/b")
        await self.answer(await self.wait_call("/probe/a"), 503)
        await self.wait_call("/probe/a", 1)
        await self.state("dual")
        metrics = await self.control("metrics")
        require(
            b"sensitive-marker" not in metrics and b"X-Probe" not in metrics,
            "metrics leak",
        )
        self.data["gauges"] = [
            s
            for s in metrics.decode().splitlines()
            if s.removeprefix("# TYPE ").startswith(
                ("kubio_target_", "kubio_pool_health_")
            )
        ]


async def run(files, runs):
    with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
        data = runs["X"] = {}
        await Drive(Path(tmp), files["X"], data).run("pools")


def audit(runs):
    row = runs["X"]
    samples = row["samples"]
    calls = row["origin"]
    front, port = row["front"], row["origin_port"]
    commands = row["commands"]
    require(not row["errors"] and row["exit"] == 0 and row["socket_removed"], "stop")
    require(all("sent_us" in c or "eof_us" in c for c in calls), "hanging peer")
    bad = [c for c in commands if c["exit"]]
    invalids = list(invalid(front, port))
    for (name, text), check, load in zip(invalids, bad[::2], bad[1::2], strict=True):
        require(
            check["config"] == load["config"] == sha(text)
            and check["field"] == load["field"] == name
            and (check["verb"], load["verb"]) == ("check", "reload"),
            "invalid candidate",
        )
    good = [c["config"] for c in commands if not c["exit"] and c["verb"] == "check"]
    fields = BASE.copy()
    expected = [config(front, port, fields)] * 2
    for key, value in CHANGES:
        fields[key] = value
        expected.append(config(front, port, fields))
    expected.extend(
        [prior.settings(front, port, "idle"), config(front, port, BASE, dual=True)]
    )
    require(
        good == list(map(sha, expected))
        and [c["config"] for c in commands if not c["exit"] and c["verb"] == "reload"]
        == good[1:],
        "generation configs",
    )
    require(all(sha(text) == k for k, text in row["configs"].items()), "config digest")

    def verify(label, generation, healthy, progress, reason):
        s = samples[label]
        p = s["probe_policies"][0]
        record = p["targets"][0]
        require(
            s["generation"] == generation
            and s["targets"][0] == [healthy]
            and p["passes"] == (3 if generation < 3 or generation == 9 else 2)
            and p["fails"] == (2 if generation < 4 or generation == 9 else 3)
            and (record["progress"], record["transition"]) == (progress, reason)
            and not s["retired_generations"],
            label,
        )
        return record

    for i in range(2):
        for prefix, count in (("passive", 0), ("stale", 0), ("pass", 1)):
            verify(prefix + str(i), 1, False, count, "passive_failure")
        passive = samples[f"passive{i}"]
        pending = [
            c
            for c in calls
            if c["path"] == "/probe/a"
            and c["generation"] == 1
            and c["rx_us"] < passive["us"] < c.get("sent_us", 0)
        ]
        require(len(pending) == 1, "passive during probe")
    verify("pass2", 1, False, 2, "passive_failure")
    verify("recovered", 1, True, 0, "probe_success")
    verify("timeout", 1, True, 1, "probe_success")
    verify("mixed", 1, False, 0, "probe_failure")
    verify("partial", 1, False, 1, "probe_failure")
    require(
        samples["mixed"]["probe_failures_total"] == 2
        and samples["mixed"]["probe_timeouts_total"] == 1
        and samples["mixed"]["health_down_total"] == 2,
        "mixed failure count",
    )
    for g in range(2, 8):
        verify(f"start{g}", g, g != 2, 0, "inherited" if g == 2 else "initial")
        require(samples[f"start{g}"]["health_inherited_total"] == 1, "inherited")
        if g == 2:
            for n in (1, 2, 3):
                verify(
                    f"inherited{n}",
                    2,
                    n == 3,
                    n % 3,
                    "probe_success" if n == 3 else "inherited",
                )
        f = 2 if g < 4 else 3
        for i in range(f):
            verify(
                f"fail{g}-{i}",
                g,
                i + 1 < f,
                (i + 1) % f,
                "probe_failure"
                if i + 1 == f
                else "probe_success"
                if g == 2
                else "initial",
            )
        verify(f"partial{g}", g, False, 1, "probe_failure")
    statuses = {}
    for req in row["requests"]:
        label = req["path"].split("/")[-1]
        status = (
            503
            if label.startswith(("partial", "held"))
            or label in ("early", "excluded", "inherited1", "inherited2")
            else 200
        )
        peers = [c for c in calls if c["path"] == req["path"]]
        reached = label.startswith(("new", "held")) or label in ("ready", "inherited3")
        require(
            req["status"] == status
            and len(peers) == int(reached)
            and all(p["status"] == status for p in peers),
            label,
        )
        statuses[label] = status
    require(len(statuses) == 20, "user denominator")
    for g in range(1, 8):
        probes = [c for c in calls if c["generation"] == g and c["path"] == "/probe/a"]
        require(
            all(p["method"] == ("HEAD" if g >= 5 else "GET") for p in probes)
            and "eof_us" in probes[-1],
            "cancel at reload",
        )
    rest, after = samples["rest"], samples["after"]
    for s in (rest, after):
        require(
            s["generation"] == 8
            and all(not s[k] for k in prior.IDLE)
            and not s["upstream_open_connections"]
            and s["probe_failures_total"] == 18
            and s["probe_timeouts_total"] == 1,
            "idle",
        )
    require(
        abs(rest["fd"] - after["fd"]) <= 2
        and after["reload_failure_total"] == len(invalids),
        "bad reloads",
    )
    verify("dual", 9, True, 1, "initial")
    d = samples["dual"]
    require(
        d["probe_policies"][1]["targets"][0]["progress"] == 0
        and d["active_probes"] == 2
        and not d["upstream_in_use"],
        "pool isolation",
    )
    family = None
    seen = set()
    for line in row["gauges"]:
        if line.startswith("# TYPE "):
            family = line.split()[2]
            require(family not in seen and line.endswith(" gauge"), "unique gauge")
            seen.add(family)
        else:
            require(line.split("{")[0].split()[0] == family, "grouped samples")
    for pool, v in enumerate([1, 0]):
        require(
            f'kubio_target_probe_progress{{pool="{pool}",target="0"}} {v}'
            in row["gauges"],
            "metrics",
        )
    pending = [c for c in calls if c["generation"] == 9 and "eof_us" in c]
    require(
        len(pending) == 2
        and all(c["rx_us"] <= row["stop_us"] <= c["eof_us"] for c in pending),
        "shutdown EOF",
    )
    return {
        "bad_check_reload_pairs": len(invalids),
        "generation": 9,
        "inherited": 1,
        "idle_fd": [rest["fd"], after["fd"]],
        "requests": statuses,
        "stale_successes_ignored": 2,
        "pending_cancelled_at_stop": 2,
    }


if __name__ == "__main__":
    trial([__file__, prior.__file__], PLAN, run, audit)
