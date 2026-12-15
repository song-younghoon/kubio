"""Real HTTP probe policies from the packaged CLI and identical Caddy inputs."""

import argparse
import asyncio
import hashlib
import http.client
import json
import os
import subprocess
import tempfile
import time
import tomllib
from collections import Counter
from contextlib import AsyncExitStack
from pathlib import Path

from m23_contracts import command, convert, protected, read, require, sha, write
from m24_deadline import C_SHA, IP

HOST = "probe-policy.test"
CAP = 35
PAYLOAD = b"ordinary request"
# Independent expected results, including the explicit/default 2xx distinction.
MATRIX = {
    "default": (None, {200, 201, 204}),
    "exact": ("200", {200}),
    "family": ("2xx", {200, 201, 204}),
}
OTHER = {
    "redirect": ("3xx", 301, True),
    "redirect-miss": ("3xx", 200, False),
    "moved": ("301", 301, True),
    "missing": ("4xx", 404, True),
    "server": ("5xx", 503, True),
    "unavailable": ("503", 503, True),
    "empty": ("204", 200, False),
    "head": (None, 204, True),
    "headers": (None, 200, True),
}
STEPS = ("initial", "held", "final", "reloaded")


def cases(generation):
    rows = {}
    if generation == 1:
        for family, (match, success) in MATRIX.items():
            for status in (200, 201, 204, 301, 503):
                rows[f"{family}-{status}"] = (match, status, status in success)
        rows.update(OTHER)
        rows["interim"] = ("204", 503, False)
    # The plain and combined pools deliberately share the first address.
    rows["combo"] = ("204", 204, True)
    rows["plain"] = (None, 200, True)
    return rows


def targets(name):
    return ["A", "B"] if name == "combo" else ["A"] if name == "plain" else [name]


def method(generation, name):
    if name == "combo":
        return "HEAD" if generation == 1 else "GET"
    return {"head": "HEAD", "headers": "GET"}.get(name)


def headers(generation, name):
    if name not in ("headers", "combo"):
        return {}
    return {
        "X-Probe": f"probecheck-{name}-{generation}",
        "X-Region": "zlocal-region",
        "X-Health-Check": "zcheck",
        "X-Health-Probe": "zhealth-probe",
        "X-Health": "zhealth",
        "X-Environment": "zenv",
        "X-Probe-Id": "zrequest",
        "User-Agent": "zprobe-suite",
    }


def source(ports, generation):
    lines = [
        "{",
        f"    admin {IP}:{ports['admin']}",
        "    persist_config off",
        "    auto_https off",
        "}",
        f"http://{HOST}:{ports['front']} {{",
        f"    bind {IP}",
    ]
    for name, (match, _, _) in cases(generation).items():
        path = f" /{name}" if name != "plain" else ""
        addresses = " ".join(f"{IP}:{ports[t]}" for t in targets(name))
        lines.append(f"    reverse_proxy{path} {addresses} {{")
        if name == "combo":
            lines.extend(
                [
                    "        lb_policy round_robin",
                    "        health_passes 1",
                    "        health_fails 1",
                ]
            )
        if match:
            lines.append(f"        health_status {match}")
        if custom := headers(generation, name):
            lines.append("        health_headers {")
            lines.extend(
                f"            {field} {value}" for field, value in custom.items()
            )
            lines.append("        }")
        if verb := method(generation, name):
            lines.append(f"        health_method {verb}")
        lines.extend(
            [
                "        health_timeout 800ms",
                f"        health_uri /probe/{generation}/{name}",
                "        health_interval 160ms",
                "    }",
            ]
        )
    return "\n".join([*lines, "}", ""])


def describe(digests):
    require(digests["C"] == C_SHA, "expected Caddy 2.11.9")
    return {
        "schema": "m25-http-1",
        "sha256": digests,
        "sources": {
            p.name: sha(p)
            for p in (Path(__file__), Path(__file__).with_name("m23_contracts.py"))
        },
        "cap_s": CAP,
        "estimate_s": {
            "setup_and_conversion": 6,
            "warmup": 1,
            "interaction": 12,
            "cleanup": 4,
        },
        "expected": {f"{g}/{k}": list(v) for g in (1, 2) for k, v in cases(g).items()},
        "criteria": [
            "No hand-written TOML. Fresh zipapp conversions agree byte-for-byte before check, run and reload.",
            "First sample after at least two completed origin responses per target. 200 with exactly one matching origin receipt or 503 with zero receipts.",
            "A 103 alone cannot restore an excluded target. Restore only after final 204. Redirect trap must receive nothing.",
            "While the combined A probe is held, GET and POST on both paths succeed. Empty probes, single static header values, no cross-pool or downstream disclosure.",
            "After reload, probe method switches HEAD to GET, headers change, plain pool remains unmodified. Both round-robin targets receive traffic.",
        ],
    }


def prepare(files, root, ports, generation):
    folder = root / str(generation)
    folder.mkdir()
    original = folder / "Caddyfile"
    out = folder / "kubio.toml"
    original.write_text(source(ports, generation))
    values = [
        v.encode()
        for name in cases(generation)
        for v in headers(generation, name).values()
    ]
    inspect = subprocess.run(
        [files["cli"], "inspect", original, "--format", "json"],
        capture_output=True,
        timeout=3,
        check=False,
    )
    protected(inspect.stdout + inspect.stderr, values)
    report = json.loads(inspect.stdout)
    require(
        inspect.returncode == 0 and report["status"] == "ready",
        "HTTP migration unexpectedly blocked",
    )
    row = convert(files, original, out, "ready", secret=values)
    require(
        read(out.with_suffix(".json")) == report | {"validation": "passed"},
        "inconsistent inspection",
    )
    row["inspect_sha256"] = hashlib.sha256(inspect.stdout).hexdigest()
    cfg = tomllib.loads(out.read_text())
    names = sorted(cfg["upstream"])
    row["order"] = [cfg["upstream"][k]["health_path"].split("/")[-1] for k in names]
    for route in cfg["site"][0]["route"]:
        name = route.get("path", "/plain")[1:]
        pool = cfg["upstream"][route["upstream"]]
        expected = cases(generation)[name][0]
        require(
            pool["targets"] == [f"http://{IP}:{ports[t]}" for t in targets(name)]
            and pool["health_path"] == f"/probe/{generation}/{name}"
            and pool["health_timeout_ms"] == 800
            and pool["health_interval_ms"] == 160
            and pool.get("health_method", "GET") == (method(generation, name) or "GET")
            and pool.get("health_status", "2xx") == (expected or "2xx")
            and {k.lower(): v for k, v in pool.get("health_headers", {}).items()}
            == {k.lower(): v for k, v in headers(generation, name).items()},
            "unexpected generated probe policy",
        )
        if name == "combo":
            require(
                pool["health_passes"] == pool["health_fails"] == 1,
                "explicit thresholds",
            )
    return row


class Session:
    def __init__(self, data):
        self.start = time.monotonic_ns()
        self.ports = data["ports"] = {}
        self.runs = data["runs"] = {}
        self.children = set()

    def now(self):
        return (time.monotonic_ns() - self.start) // 1000

    async def origin(self, target, reader, writer):
        task = asyncio.current_task()
        self.children.add(task)
        row = None
        raw = self.raw
        try:
            async with asyncio.timeout(2):
                accept = self.now()
                request = await reader.readuntil(b"\r\n\r\n")
                first, *lines = request.decode("latin1").split("\r\n")
                verb, path, _ = first.split()
                fields = {}
                for line in filter(None, lines):
                    k, _, v = line.partition(":")
                    fields.setdefault(k.lower(), []).append(v.strip())
                require("transfer-encoding" not in fields, "unexpected transfer coding")
                content = await reader.readexactly(
                    int(fields.get("content-length", ["0"])[0])
                )
                probe = path.startswith("/probe/")
                require(path != "/trap", "redirect followed")
                generation = int(path.split("/")[2]) if probe else self.generation
                name = path.split("/")[-1]
                wanted = headers(generation, name) if probe else {}
                expected = {k.lower(): [v] for k, v in wanted.items()}
                ua = fields.get("user-agent", [])
                clean = all(
                    fields.get(k, []) == expected.get(k, [])
                    for k in (
                        "x-probe",
                        "x-region",
                        "x-health-check",
                        "x-health-probe",
                        "x-health",
                        "x-environment",
                        "x-probe-id",
                    )
                )
                clean &= (
                    ua == expected["user-agent"]
                    if expected
                    else "zprobe-suite" not in ua
                )
                serial = len(raw["origin"]) + 1
                row = {
                    "id": serial,
                    "target": target,
                    "name": name,
                    "path": path,
                    "generation": generation,
                    "accept_us": accept,
                    "rx_us": self.now(),
                    "method": verb,
                    "request_bytes": len(content),
                    "probe": probe,
                    "headers_match": clean,
                    "custom_fields": sorted(expected),
                    "user_id": fields.get("x-request-sequence", [""])[0],
                    "body_match": content == (PAYLOAD if verb == "POST" else b""),
                }
                raw["origin"].append(row)
                code = 200
                body = target.encode()
                if probe:
                    code = cases(generation)[name][1]
                    body = b""
                    if name == "interim" and self.phase != "initial":
                        code = 204
                        row["interim_us"] = self.now()
                        writer.write(b"HTTP/1.1 103 Early Hints\r\n\r\n")
                        await writer.drain()
                        await self.release.wait()
                    if name == "combo" and target == "A" and generation == 1:
                        await self.release.wait()
                extra = "Location: /trap\r\n" if code == 301 else ""
                reply = f"HTTP/1.1 {code} test\r\n{extra}Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                row.update(status=code, header_us=self.now(), response_bytes=len(body))
                writer.write(reply + body)
                await writer.drain()
        except Exception as exc:  # noqa: BLE001 - do not preserve raw request text
            raw["errors"].append([target, type(exc).__name__])
        finally:
            if row is not None:
                row["closed_us"] = self.now()
            writer.close()
            self.children.discard(task)

    async def wait(self, predicate):
        async with asyncio.timeout(2):
            while not predicate():
                require(not self.raw["errors"], "origin fault")
                await asyncio.sleep(0.003)

    def client(self, row):
        conn = http.client.HTTPConnection(IP, self.ports["front"], timeout=1)
        try:
            conn.request(
                row["method"],
                "/" + row["name"],
                body=PAYLOAD if row["method"] == "POST" else None,
                headers={
                    "Host": HOST,
                    "X-Request-Sequence": row["id"],
                    "User-Agent": "ordinary-client",
                },
            )
            reply = conn.getresponse()
            content = reply.read(1024)
            row.update(
                status=reply.status,
                target=content.decode() if reply.status == 200 else "",
                end_us=self.now(),
            )
        finally:
            conn.close()

    async def send(self, name, verb):
        clients = self.raw["clients"]
        row = {
            "id": str(len(clients) + 1),
            "generation": self.generation,
            "step": self.phase,
            "name": name,
            "method": verb,
            "start_us": self.now(),
        }
        clients.append(row)
        await asyncio.to_thread(self.client, row)

    async def snapshot(self, folder):
        result = {"us": self.now()}
        if self.arm == "X":
            reader, writer = await asyncio.open_unix_connection(
                folder / ".kubio/kubio.toml.sock"
            )
            try:
                writer.write(b"status\n")
                require(await reader.readline() == b"OK\n", "status socket")
                status = json.loads(await reader.readline())
                result.update(
                    {
                        k: status[k]
                        for k in (
                            "generation",
                            "targets",
                            "probe_failures_total",
                            "probe_timeouts_total",
                            "active_probes",
                        )
                    }
                )
            finally:
                writer.close()
                await writer.wait_closed()
        self.raw["samples"][self.phase] = result

    async def exercise(self, folder):
        generation = self.generation

        def calls():
            return [
                r
                for r in self.raw["origin"]
                if r["generation"] == generation and r["probe"]
            ]

        def ready():
            counts = Counter(
                (r["name"], r["target"], r["status"])
                for r in calls()
                if "closed_us" in r
            )
            return all(
                counts[(name, t, code)] >= 2
                for name, (_, code, _) in cases(generation).items()
                for t in targets(name)
            )

        await self.wait(ready)
        await self.snapshot(folder)
        if generation == 1:
            for name in cases(1):
                await self.send(name, "GET")
            self.phase = "held"
            self.release.clear()
            try:
                await self.wait(
                    lambda: (
                        {"combo", "interim"}
                        <= {r["name"] for r in calls() if "closed_us" not in r}
                    )
                )
                await self.snapshot(folder)
                await asyncio.gather(
                    self.send("interim", "GET"),
                    *(
                        self.send(n, v)
                        for n in ("combo", "plain")
                        for v in ("GET", "POST")
                    ),
                )
            finally:
                self.phase = "final"
                self.release.set()
            await self.wait(
                lambda: (
                    sum(
                        r.get("status") == 204 and r["name"] == "interim"
                        for r in calls()
                    )
                    >= 2
                )
            )
            await self.snapshot(folder)
            await self.send("interim", "GET")
        else:
            await asyncio.gather(
                *(self.send(n, v) for n in ("combo", "plain") for v in ("GET", "POST"))
            )

    async def apply(self, files, folder, env, proof):
        gen = self.generation
        caddy = self.arm == "C"
        name = "Caddyfile" if caddy else "kubio.toml"
        path = folder / name
        (folder / str(gen) / name).replace(path)
        args = ["--config", name] if caddy else ["-c", name]
        binary = files[self.arm]
        verb = "run" if gen == 1 else "reload"
        proof[f"{self.arm}_check_sha256"] = sha(path)
        await asyncio.to_thread(
            command, binary, ["adapt" if caddy else "check", *args], env, folder
        )
        proof[f"{self.arm}_{verb}_sha256"] = sha(path)
        require(
            sha(path) == proof["input_sha256" if caddy else "toml_sha256"],
            "served bytes",
        )
        self.raw["apply_us"][str(gen)] = self.now()
        if gen == 2:
            if caddy:
                args.extend(["--address", f"{IP}:{self.ports['admin']}"])
            await asyncio.to_thread(command, binary, ["reload", *args], env, folder)
            return None
        return await asyncio.create_subprocess_exec(
            binary,
            "run",
            *args,
            cwd=folder,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

    async def logs(self, proc):
        async for line in proc.stderr:
            protected(
                line, [v.encode() for g in (1, 2) for v in headers(g, "combo").values()]
            )
            if self.arm == "C" and line.startswith(b"{"):
                entry = json.loads(line)
                if entry.get("msg") in (
                    "unexpected status code",
                    "status code out of tolerances",
                    "host is up",
                ):
                    self.raw["events"].append(
                        {"us": self.now(), "event": entry["msg"], "host": entry["host"]}
                    )

    async def run(self, files, folder, data):
        env = dict(
            os.environ,
            HOME=str(folder),
            XDG_CONFIG_HOME=str(folder),
            XDG_DATA_HOME=str(folder),
            NO_PROXY="*",
            no_proxy="*",
        )
        async with AsyncExitStack() as stack:
            for target in sorted(
                {t for name in cases(1) for t in targets(name)} | {"front", "admin"}
            ):
                server = await stack.enter_async_context(
                    await asyncio.start_server(
                        lambda r, w, t=target: self.origin(t, r, w), IP, 0
                    )
                )
                self.ports[target] = server.sockets[0].getsockname()[1]
                if target in ("front", "admin"):
                    setattr(self, target, server)
            data["conversion"] = {
                str(g): prepare(files, folder, self.ports, g) for g in (1, 2)
            }
            self.admin.close()
            self.front.close()
            for self.arm in ("C", "X"):
                self.raw = self.runs[self.arm] = {
                    "origin": [],
                    "clients": [],
                    "events": [],
                    "samples": {},
                    "apply_us": {},
                    "errors": [],
                }
                self.phase = "initial"
                self.release = asyncio.Event()
                self.release.set()
                self.generation = 1
                child = await self.apply(files, folder, env, data["conversion"]["1"])
                log = asyncio.create_task(self.logs(child))
                try:
                    await self.exercise(folder)
                    self.phase = "reloaded"
                    self.generation = 2
                    await self.apply(files, folder, env, data["conversion"]["2"])
                    await self.exercise(folder)
                finally:
                    if child.returncode is None:
                        child.terminate()
                    try:
                        await asyncio.wait_for(child.wait(), 2)
                    except TimeoutError:
                        child.kill()
                        await child.wait()
                    self.raw["exit"] = child.returncode
                    await log
                    await self.wait(lambda: not self.children)


def expected_jobs(step):
    if step == "initial":
        return [(n, "GET") for n in cases(1)]
    extra = [("interim", "GET")] if step != "reloaded" else []
    if step != "final":
        extra.extend((n, v) for n in ("combo", "plain") for v in ("GET", "POST"))
    return extra


def audit_arm(arm, raw, configs):
    require(raw["exit"] == 0 and not raw["errors"], "proxy or origin failure")
    receipts = {}
    probes = []
    for i, row in enumerate(raw["origin"], 1):
        name, g = row["name"], row["generation"]
        label = f"{arm} {g} {name}"
        require(
            row["id"] == i
            and row["target"] in targets(name)
            and raw["apply_us"][str(g)]
            <= row["accept_us"]
            <= row["rx_us"]
            <= row["header_us"]
            <= row["closed_us"],
            label + " receipt",
        )
        require(
            row["headers_match"] and row["body_match"], label + " request integrity"
        )
        if not row["probe"]:
            require(
                row["user_id"]
                and row["user_id"] not in receipts
                and not row["custom_fields"],
                label + " ordinary",
            )
            receipts[row["user_id"]] = row
            continue
        probes.append(row)
        expected = cases(g)[name][1]
        if "interim_us" in row:
            require(
                name == "interim"
                and row["rx_us"] <= row["interim_us"] <= row["header_us"],
                "provisional response",
            )
            expected = 204
        require(
            row["path"] == f"/probe/{g}/{name}"
            and row["method"] == (method(g, name) or "GET")
            and row["status"] == expected
            and not row["user_id"]
            and row["request_bytes"] == row["response_bytes"] == 0
            and row["custom_fields"] == sorted(k.lower() for k in headers(g, name)),
            label + " probe",
        )
    evidence = {}
    for step in STEPS:
        gen = 2 if step == "reloaded" else 1
        jobs = [r for r in raw["clients"] if r["step"] == step]
        sample = raw["samples"][step]
        require(
            Counter((r["name"], r["method"]) for r in jobs)
            == Counter(expected_jobs(step)),
            step + " users",
        )
        statuses = {k: v[2] for k, v in cases(gen).items()}
        if step == "final":
            statuses["interim"] = True
        if arm == "X":
            order = configs[str(gen)]["order"]
            require(
                sample["targets"] == [[statuses[k]] * len(targets(k)) for k in order]
                and sample["generation"] == gen
                and not sample["probe_timeouts_total"],
                step + " management",
            )
        if step in ("initial", "reloaded"):
            for name in statuses:
                for target in targets(name):
                    require(
                        sum(
                            r["target"] == target
                            and r["generation"] == gen
                            and r["name"] == name
                            and r["closed_us"] <= sample["us"]
                            for r in probes
                        )
                        >= 2,
                        name + " before sample",
                    )
        if step == "held":
            for name, key in (("combo", "rx_us"), ("interim", "interim_us")):
                require(
                    any(
                        r["name"] == name
                        and key in r
                        and r[key] <= sample["us"]
                        and r["header_us"] >= max(j["end_us"] for j in jobs)
                        for r in probes
                    ),
                    name + " concurrency barrier",
                )
        for job in jobs:
            name = job["name"]
            label = f"{arm} {step} {name}"
            ok = statuses[name]
            require(
                job["generation"] == gen
                and job["status"] == (200 if ok else 503)
                and sample["us"] <= job["start_us"] <= job["end_us"],
                label + " downstream",
            )
            origin = receipts.pop(job["id"], None)
            if ok:
                require(
                    origin
                    and origin["status"] == 200
                    and origin["method"] == job["method"]
                    and origin["generation"] == gen
                    and origin["target"] == job["target"]
                    and origin["path"] == "/" + name
                    and origin["request_bytes"]
                    == (len(PAYLOAD) if job["method"] == "POST" else 0)
                    and job["start_us"]
                    <= origin["rx_us"]
                    <= origin["header_us"]
                    <= job["end_us"],
                    label + " upstream",
                )
            else:
                require(not origin and not job["target"], label + " excluded")
            evidence.setdefault(f"{step}/{name}", []).append(job["status"])
        if step in ("held", "reloaded"):
            require(
                {j["target"] for j in jobs if j["name"] == "combo"} == {"A", "B"},
                "round robin",
            )
    require(
        not receipts
        and [j["id"] for j in raw["clients"]]
        == [str(i + 1) for i in range(len(raw["clients"]))],
        "unexpected requests",
    )
    return evidence


def audit(data):
    for generation in (1, 2):
        row = data["conversion"][str(generation)]
        action = "run" if generation == 1 else "reload"
        require(
            row["input_sha256"]
            == hashlib.sha256(source(data["ports"], generation).encode()).hexdigest()
            == row["C_check_sha256"]
            == row[f"C_{action}_sha256"]
            and row["toml_sha256"]
            == row["repeat_sha256"]
            == row["X_check_sha256"]
            == row[f"X_{action}_sha256"]
            and row["exit"] == 0
            and row["validation"] == "passed"
            and row["status"] == "ready"
            and row["mode"] == 0o600
            and sorted(row["order"]) == sorted(cases(generation)),
            "generation inputs",
        )
    caddy, kubio = (audit_arm(a, data["runs"][a], data["conversion"]) for a in "CX")
    require(caddy == kubio, "service mismatch")
    return {
        "automatic": len(caddy),
        "mapped": 0,
        "blocked": 0,
        "failed": 0,
        "not_run": 0,
        "status_matrix": 15,
        "observed_per_server": caddy,
    }


def replay(path):
    seal = path.with_suffix(".plan.json")
    spec = read(seal)
    data = read(path)
    require(
        spec == describe(spec["sha256"])
        and data["plan_sha256"] == sha(seal)
        and 0 < data["elapsed_s"] <= CAP,
        "plan or time",
    )
    result = audit(data)
    require(result == data["summary"], "summary drift")
    print(json.dumps(result, sort_keys=True))


def main():
    start = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    for k in ("kubio", "cli", "caddy"):
        parser.add_argument("--" + k, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--audit", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.audit:
        return replay(args.audit)
    files = {
        "C": args.caddy.resolve(),
        "X": args.kubio.resolve(),
        "cli": args.cli.resolve(),
    }
    spec = describe({k: sha(v) for k, v in files.items()})
    seal = args.output.with_suffix(".plan.json")
    require(not args.output.exists(), "fresh output required")
    if args.dry_run:
        write(seal, spec)
        print(json.dumps(spec))
        return
    require(spec == read(seal), "dry run first")
    data = {"plan_sha256": sha(seal)}
    try:
        with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
            asyncio.run(
                asyncio.wait_for(Session(data).run(files, Path(tmp), data), CAP - 6)
            )
        data["summary"] = audit(data)
    finally:
        data["elapsed_s"] = time.monotonic() - start
        write(args.output, data)
    replay(args.output)


if __name__ == "__main__":
    main()
