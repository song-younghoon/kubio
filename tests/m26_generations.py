"""Replay gated ordinary failures, generation changes and mixed counting policies."""

import asyncio
import json
import os
import tempfile
from pathlib import Path

import m24_lifecycle as fixture
import m25_generations as prior
from m24_lifecycle import IP, require
from m25_trial import trial

K = "consecutive"
X = "caddy_2_11_9"
POOLS = "ab"
# Apply the same result to each pool. Signed digits describe eligibility and
# progress in pools a / b, separately from the raw streak and the last change.
# B = begin, H = hold two users each, P = release one each with 503, I = reject
# a reload, T = expire, F = wrong status (204), S = expected 200.
STAGES = [
    (
        [None, X],
        [
            "B +0 +0",
            "H +0 +0",
            "F +1 +1",
            "P -0 -0",
            "S -0 -0",
            "S -1 -1",
            "S -2 -2",
            "P -0 -0",
            "S -0 -0",
            "S -1 -1",
            "S -2 -2",
            "S +0 +0",
            "T +1 +1",
            "F -0 -0",
            "S -1 -1",
            "F -0 -1",
            "S -1 -2",
            "I -1 -2",
        ],
    ),
    (
        [None, X],
        [
            "B -0 -0",
            "S -1 -1",
            "F -0 -1",
            "S -1 -2",
            "S -2 +0",
            "S +0 +0",
            "F +1 +1",
            "S +0 +1",
            "F +1 -0",
            "F -0 -0",
            "S -1 -1",
            "S -2 -2",
        ],
    ),
    ([K, K], ["B +0 +0", "F +1 +1", "S +0 +0", "F +1 +1", "F -0 -0", "S -1 -1"]),
    ([X, X], ["B +0 +0", "F +1 +1", "S +1 +1", "F -0 -0", "S -1 -1"]),
    ([X, X], ["B -0 -0", "S -1 -1", "F -1 -1", "S -2 -2", "S +0 +0"]),
    ([], []),
    ([K, X], ["B +0 +0", "F +1 +1", "S +0 +1"]),
    ([], []),
    ([K, X], ["B +0 +0", "F +1 +1", "S +0 +1", "F +1 -0"]),
]
INVALID_VALUES = [
    '"unknown"',
    '"caddy-2.11.9"',
    '"CADDY_2_11_9"',
    '""',
    "42",
    "false",
    '["consecutive"]',
    '"consecutive"\nhealth_counting="caddy_2_11_9"',
]
PLAN = {
    "schema": "m26-generations-1",
    "cap_s": 55,
    "estimate_s": {"prepare": 2, "checks": 12, "gated_requests": 18, "cleanup": 3},
    "actions": "B start, H hold two GETs per pool, P release one with 503 per pool, I invalid reload, T timeout, F status 204, S status 200. Each signed progress is + up or - down. Pool order a,b.",
    "stages": [list(stage) for stage in STAGES],
    "passive": "Start users before F. Release the first with an active failure count of one, the other with two earned passes. Each stale 200 contributes to observed successes only.",
    "reload": "Inherit only exclusions on identical active generations 2,5. Explicit consecutive after omission is a fresh configuration. Reject invalid check/reload pairs. No extra failures from pending checks.",
    "cleanup": "No leases, probes, queue, transport or retired generations at idle. FD spread <=2. Cancel both pending probes at each active reload and shutdown. No lost users.",
    "timeout_ms": [350, 900],
}


def configuration(front, port, modes):
    if not modes:
        return fixture.settings(front, port, "idle")
    text = f'[server]\nhttp_listen="{IP}:{front}"\n'
    routes = '[[site]]\nhost="isolate.test"\ntls="off"\n'
    for name, mode in zip(POOLS, modes, strict=True):
        text += f"""[upstream.{name}]
targets=["http://{IP}:{port}"]
max_in_flight=2
header_timeout_ms=4000
health_path="/probe/{name}"
health_status="200"
health_interval_ms=50
health_timeout_ms=500
health_fails=2
health_passes=3
"""
        if mode is not None:
            text += f'health_counting="{mode}"\n'
        routes += f'[[site.route]]\npath_prefix="/{name}"\nupstream="{name}"\n'
    return text + routes


def invalid(front, port):
    for value in INVALID_VALUES:
        yield "counting", prior.config(front, port, {"counting": value})
    for mode in (K, X):
        yield (
            "counting",
            prior.config(front, port, {"counting": json.dumps(mode)}, missing=True),
        )
    for name in ("passes", "fails"):
        for value in ("0", "65536"):
            yield (
                name,
                prior.config(front, port, {"counting": json.dumps(X), name: value}),
            )
    yield from prior.invalid(front, port)


class Drive(prior.Drive):
    def config(self, mode):
        return configuration(self.front, self.origin, STAGES[0][0])

    async def reject(self, key, text):
        self.key = key
        self.file.write_text(text)
        await self.cli("check", False)
        await self.cli("reload", False)

    async def capture(self, label):
        async with asyncio.timeout(1):
            while True:
                await self.state(label)
                s = self.samples[label]
                if s["active_probes"] == 2 and s["upstream_in_use"] == s[
                    "active_requests"
                ] == 2 * len(self.held):
                    break
                await asyncio.sleep(0.002)
        raw = await self.control("metrics")
        require(
            b"sensitive-marker" not in raw and b"X-Probe" not in raw,
            "metric disclosure",
        )
        s["gauges"] = [
            line
            for line in raw.decode().splitlines()
            if line.removeprefix("# TYPE ").startswith(
                ("kubio_target_", "kubio_pool_health_")
            )
        ]

    async def route(self, pool, label):
        # Wait for either actual origin receipt or a local 503, never infer
        # reachability from status or a sleep. Probes remain held on both pools.
        path = f"/{pool}/{label}"
        task = asyncio.create_task(self.request(path))
        try:
            async with asyncio.timeout(1):
                while not task.done():
                    call = next((c for c in self.calls if c["path"] == path), None)
                    if call:
                        await self.answer(call, 200)
                        break
                    await asyncio.sleep(0.001)
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def step(self, action, label, rejected):
        if action == "H":
            for i in range(2):
                group = []
                self.held.append(group)
                for pool in POOLS:
                    path = f"/{pool}/held{i}"
                    task = asyncio.create_task(self.request(path))
                    group.append((task, await self.wait_call(path)))
        elif action == "P":
            for task, call in self.held.pop(0):
                await self.answer(call, 503)
                await task
        elif action == "I":
            await self.reject(*next(rejected))
        elif action in "SFT":
            if action != "T":
                for probe in self.probes:
                    await self.answer(probe, 200 if action == "S" else 204)
            self.index += 1
        self.probes = [await self.wait_call("/probe/" + p, self.index) for p in POOLS]
        await self.capture(label)
        if len(self.held) < 2:
            for p in POOLS:
                await self.route(p, label)

    async def pools(self):
        self.held = []
        rejected = invalid(self.front, self.origin)
        self.data["reload_us"] = {}
        for g, (modes, steps) in enumerate(STAGES, 1):
            if g > 1:
                self.data["reload_us"][str(g)] = self.now()
                await self.change(configuration(self.front, self.origin, modes))
            if not modes:
                await self.idle(f"rest{g}")
                if g == 6:
                    for name, text in rejected:
                        await self.reject(name, text)
                    await self.request("/a/idle")
                    await self.idle("rejected")
                continue
            self.index = 0
            for i, step in enumerate(steps):
                await self.step(step[0], f"g{g}-{i}", rejected)


async def run(files, runs):
    with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
        row = runs["dual"] = {}
        await Drive(Path(tmp), files["X"], row).run("pools")


def audit_config(data):
    front, port = data["front"], data["origin_port"]
    commands = data["commands"]
    bad = [c for c in commands if c["exit"]]
    invalids = list(invalid(front, port))
    for (key, text), check, reload in zip(invalids, bad[::2], bad[1::2], strict=True):
        require(
            check["config"] == reload["config"] == prior.sha(text)
            and (check["verb"], reload["verb"]) == ("check", "reload")
            and check["field"] == reload["field"] == key
            and check["exit"] == reload["exit"] == 1,
            "rejected check/reload " + key,
        )
    valid = [configuration(front, port, modes) for modes, _ in STAGES]
    require(data["configs"] == {prior.sha(t): t for t in valid}, "actual TOML")
    for verb, inputs in [("check", valid), ("reload", valid[1:])]:
        require(
            [c["config"] for c in commands if not c["exit"] and c["verb"] == verb]
            == [prior.sha(t) for t in inputs],
            "config " + verb,
        )
    s = data["samples"]
    require(
        s["g1-16"]["us"] < bad[0]["us"] < bad[1]["us"] < s["g1-17"]["us"]
        and s["g1-17"]["reload_failure_total"] == 1,
        "invalid during live recovery",
    )
    return len(invalids)


def audit_metrics(sample):
    lines = sample["gauges"]
    expected = {"kubio_target_count 2"}
    for i, policy in enumerate(sample["probe_policies"]):
        mode = int(policy["health_counting"] == X)
        row = policy["targets"][0]
        for key, n in [("passes", 3), ("fails", 2), ("counting_caddy_2_11_9", mode)]:
            expected.add(f'kubio_pool_health_{key}{{pool="{i}"}} {n}')
        for key, n in [
            ("healthy", int(sample["targets"][i][0])),
            ("consecutive_probe_failures", row["failures"]),
            ("consecutive_probe_successes", row["successes"]),
            ("probe_progress", row["progress"]),
        ]:
            expected.add(f'kubio_target_{key}{{pool="{i}",target="0"}} {n}')
    family = None
    families = set()
    for line in lines:
        if line.startswith("# TYPE "):
            family = line.split()[2]
            require(family not in families and line.endswith(" gauge"), "gauge family")
            families.add(family)
        else:
            require(
                line in expected and line.split("{")[0].split()[0] == family,
                "metric grouping and values " + line,
            )
            expected.remove(line)
    require(not expected, "missing metrics")


def audit_routes(data, expected):
    users = data["requests"]
    calls = [c for c in data["origin"] if not c["path"].startswith("/probe/")]
    require(
        len(users) == len(expected)
        and len(calls) == sum(v[2] for v in expected.values()),
        "request totals",
    )
    for req in users:
        path = req["path"]
        g, status, reached, before, after = expected.pop(path)
        rows = [c for c in calls if c["path"] == path]
        require(
            req["generation"] == g
            and req["status"] == status
            and len(rows) == int(reached)
            and before <= req["start_us"] <= req["end_us"] <= after,
            path,
        )
        for c in rows:
            require(
                c["generation"] == g
                and c["status"] == status
                and c["method"] == "GET"
                and req["start_us"] <= c["rx_us"] <= c["sent_us"] <= req["end_us"],
                "receipt " + path,
            )
    require(not expected, "missing users")
    for i, (start, passive) in enumerate([(2, 3), (6, 7)]):
        s = data["samples"]
        for pool in POOLS:
            user = next(c for c in calls if c["path"] == f"/{pool}/held{i}")
            require(
                s[f"g1-{start}"]["us"] < user["sent_us"] < s[f"g1-{passive}"]["us"],
                "late passive 503",
            )
    return {
        "user_requests": len(users),
        "origin_receipts": len(calls),
        "passive_503": 4,
    }


def audit(runs):
    data = runs["dual"]
    require(
        data["exit"] == 0 and data["socket_removed"] and not data["errors"], "shutdown"
    )
    invalids = audit_config(data)
    samples = data["samples"]
    counters = dict.fromkeys(
        (
            "probes_total",
            "probe_failures_total",
            "probe_timeouts_total",
            "health_down_total",
            "health_up_total",
            "health_inherited_total",
        ),
        0,
    )
    users = {
        "/a/idle": (6, 200, False, samples["rest6"]["us"], samples["rejected"]["us"])
    }
    for p in POOLS:
        for i, end in enumerate((3, 7)):
            users[f"/{p}/held{i}"] = (
                1,
                503,
                True,
                samples["g1-0"]["us"],
                samples[f"g1-{end}"]["us"],
            )
    fds = []
    timeout_ms = []
    cancelled = 0
    held = 0
    for g, (modes, steps) in enumerate(STAGES, 1):
        calls = [
            c
            for c in data["origin"]
            if c["generation"] == g and c["path"].startswith("/probe/")
        ]
        if not modes:
            require(not calls, "idle origin")
            for label in [f"rest{g}"] + (["rejected"] if g == 6 else []):
                s = samples[label]
                require(
                    s["generation"] == g
                    and all(not s[k] for k in fixture.IDLE)
                    and not s["upstream_open_connections"]
                    and all(s[key] == v for key, v in counters.items()),
                    "idle " + label,
                )
                fds.append(s["fd"])
            continue
        inherited = g in (2, 5)
        previous = [not inherited] * 2
        reasons = ["inherited" if inherited else "initial"] * 2
        counters["health_inherited_total"] += 2 * int(inherited)
        counters["probes_total"] += 2
        streak = 0
        expected_len = 1 + sum(step[0] in "SFT" for step in steps)
        probes = [[c for c in calls if c["path"] == "/probe/" + p] for p in POOLS]
        require(
            len(calls) == 2 * expected_len
            and all(len(p) == expected_len for p in probes),
            "exact probes",
        )
        index = 0
        for i, step in enumerate(steps):
            label = f"g{g}-{i}"
            s = samples[label]
            action, *states = step.split()
            if action == "H":
                held = 4
            elif action == "P":
                held -= 2
            elif action in "SFT":
                counters["probes_total"] += 2
                counters["probe_failures_total"] += 2 * int(action != "S")
                counters["probe_timeouts_total"] += 2 * int(action == "T")
                streak = max(0, streak) + 1 if action == "S" else min(0, streak) - 1
                for pool in probes:
                    probe = pool[index]
                    end = probe["eof_us" if action == "T" else "sent_us"]
                    require(
                        probe["rx_us"]
                        <= samples[f"g{g}-{i - 1}"]["us"]
                        < end
                        < pool[index + 1]["rx_us"],
                        "completion order " + label,
                    )
                    if action == "T":
                        elapsed = (end - probe["rx_us"]) / 1000
                        lo, hi = PLAN["timeout_ms"]
                        require(
                            lo <= elapsed <= hi and "status" not in probe, "deadline"
                        )
                        timeout_ms.append(elapsed)
                    else:
                        require(
                            probe["status"] == (200 if action == "S" else 204),
                            "probe status",
                        )
                index += 1
            for j, (mode, state) in enumerate(zip(modes, states, strict=True)):
                up = state[0] == "+"
                if up != previous[j]:
                    counters["health_up_total" if up else "health_down_total"] += 1
                    reasons[j] = (
                        "passive_failure"
                        if action == "P"
                        else "probe_success"
                        if up
                        else "probe_failure"
                    )
                    previous[j] = up
                policy = s["probe_policies"][j]
                row = policy["targets"][0]
                require(
                    s["targets"][j] == [up]
                    and policy["health_counting"] == (mode or K)
                    and (policy["passes"], policy["fails"]) == (3, 2)
                    and (row["progress"], row["transition"])
                    == (int(state[1]), reasons[j])
                    and (row["successes"], row["failures"])
                    == (max(0, streak), max(0, -streak)),
                    f"state {label} pool {j}",
                )
                probe = probes[j][index]
                end = probe["eof_us"] if "eof_us" in probe else probe["sent_us"]
                require(
                    probe["method"] == "GET" and probe["rx_us"] <= s["us"] < end,
                    "pending " + label,
                )
                if held < 4:
                    users[f"/{POOLS[j]}/{label}"] = (
                        g,
                        200 if up else 503,
                        up,
                        s["us"],
                        end,
                    )
            require(
                s["generation"] == g
                and not s["retired_generations"]
                and s["active_probes"] == 2
                and not s["upstream_waiting"]
                and s["upstream_in_use"] == s["active_requests"] == held
                and all(s[key] == v for key, v in counters.items()),
                "totals " + label,
            )
            audit_metrics(s)
        shutdown = g == len(STAGES)
        boundary = data["stop_us"] if shutdown else data["reload_us"][str(g + 1)]
        for pool in probes:
            final = pool[-1]
            require(
                final["rx_us"] <= boundary <= final["eof_us"] and "status" not in final,
                "cancelled pending",
            )
            cancelled += 1
    require(
        max(fds) - min(fds) <= 2
        and samples["rejected"]["reload_failure_total"] == invalids,
        "FD or rejections",
    )
    return {
        **audit_routes(data, users),
        "generations": len(STAGES),
        "bad_check_reload_pairs": invalids,
        "prior_rejections": len(
            list(prior.invalid(data["front"], data["origin_port"]))
        ),
        "idle_fd": fds,
        "timeout_ms": timeout_ms,
        "stop_ms": (data["stop_end_us"] - data["stop_us"]) / 1000,
        "stale_successes_ignored": 4,
        "cancelled_on_reload": cancelled - 2,
        "cancelled_at_stop": 2,
        "counters": counters,
    }


if __name__ == "__main__":
    trial([__file__, prior.__file__, fixture.__file__], PLAN, run, audit)
