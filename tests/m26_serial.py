"""Replay M25's serialized scripts against Caddy, native K and migrated X."""

import argparse
import asyncio
import errno
import hashlib
import http.client
import json
import os
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path

import m23_contracts
import m25_serial as prior
from m24_deadline import C_SHA, HOST, IP, Trial, require, save, sha

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/m25/Caddyfile.blocked"
DECISION = ROOT / "bench/results/m25/decision.json"
FIXED = {"front": 18080, "A": 9101, "B": 9102}
CASES = prior.CASES | {"example": prior.CASES["both"]}
POLICY = "caddy_2_11_9"
SELECT = ("--probe-counting", "caddy-2.11.9")
CONTROL = {
    "admin": {"disabled": True, "config": {"persist": False}},
    "logging": {"logs": {"default": {"level": "DEBUG"}}},
}
CAP = 60


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def states(arm, case):
    # Count the relevant suffix of the results since the last transition.
    # In cumulative mode only the total within that segment matters.
    passes, fails, prefix, series, _ = CASES[case]
    history = prefix + series
    start, up = 0, True
    rows = []
    for i in range(1, len(history) + 1):
        segment = history[start:i]
        if arm == "K":
            segment = segment.rsplit("S" if up else "F", 1)[-1]
        progress = segment.count("F" if up else "S")
        if progress == ((fails if up else passes) or 1):
            up = not up
            progress = 0
            start = i
        rows.append({"up": up, "progress": progress})
    return rows


def symbols(rows):
    return "".join("+" if row["up"] else "-" for row in rows)


def expected(case):
    passes, fails, prefix, series, n = CASES[case]
    return {
        "passes": passes,
        "fails": fails,
        "precondition": prefix,
        "sequence": series,
        "origins": n,
        "K": symbols(states("K", case)),
        "X": symbols(states("X", case)),
    }


def plan(hashes, paths):
    baseline = json.loads(DECISION.read_bytes())
    require(
        hashes["C"] == C_SHA and hashes.keys() == paths.keys() == {"C", "X", "cli"},
        "binary",
    )
    for case in prior.CASES:
        for arm, key in [("K", "serial-x"), ("X", "serial-c")]:
            require(expected(case)[arm] == baseline[key][case]["observed"], case)
    return {
        "schema": "m26-serial-1",
        "sha256": hashes,
        "executables": paths,
        "sources": {
            str(p.relative_to(ROOT)): sha(p)
            for p in (
                Path(__file__).resolve(),
                Path(prior.__file__),
                Path(m23_contracts.__file__),
                Path(prior.__file__).with_name("m24_deadline.py"),
                Path(prior.__file__).with_name("m24_deadline_audit.py"),
                DECISION,
                EXAMPLE,
            )
        },
        "cases": {k: expected(k) for k in CASES},
        "cap_s": CAP,
        "estimate_s": {
            "setup_and_conversion": 12,
            "warmup": 0,
            "exercise": 30,
            "cleanup": 3,
        },
        "criteria": [
            "C uses Caddy adapt with top-level admin/logging isolation only. K native and X converted use one Kubio binary and identical pool options except counting.",
            "C and X must match M25 C, K must match M25 X. Include initial exclusion F in the 63 steps. Report the original example separately.",
            "No extra A completion between state observations and four ordinary GETs. Verify every receipt, or 503 with zero receipts, and both Kubio progress traces against the offline comparison.",
            "Use original example ports unless in use. If busy also check the exact original input and report the separate port-only execution.",
        ],
    }


def source(case, ports):
    if case == "example":
        text = EXAMPLE.read_text()
        for key, old in FIXED.items():
            text = text.replace(f":{old}", f":{ports[key]}")
        return text
    # The M25 global debug block is an instrumentation setting, not CLI input.
    return prior.config("C", case, ports).split("}\n", 1)[1]


def native(case, ports):
    # Separate K control. No edits to any generated TOML.
    text = prior.config("K", "both" if case == "example" else case, ports)
    text = text.replace(
        'upstream = "pool"', 'upstream = "pool_1"\npreserve_host = true'
    ).replace("[upstream.pool]", "[upstream.pool_1]")
    if case == "example":
        text = (
            text.replace(HOST, "policy.test")
            .replace(
                'health_path = "/health"',
                'health_path = "/ready"\nhealth_method = "HEAD"\nhealth_status = "204"\n'
                'health_headers = { X-Probe = "kubio", X-Region = "local" }',
            )
            .replace(
                f"health_interval_ms = {prior.INTERVAL}", "health_interval_ms = 250"
            )
            .replace("health_timeout_ms = 500", "health_timeout_ms = 800")
        )
    return text


def needed(case):
    passes, fails = CASES[case][:2]
    return sorted(
        f"probe_{k}_semantics"
        for k, n in [("passes", passes), ("fails", fails)]
        if n and n > 1
    )


def command(folder, args, status=0):
    proc = subprocess.run(args, capture_output=True, cwd=folder, timeout=3, check=False)
    require(proc.returncode == status, f"{args[1]} exit {proc.returncode}")
    return proc.stdout


def prepare(files, folder, case, ports, row):
    folder.mkdir()
    src = folder / (EXAMPLE.name if case == "example" else "Caddyfile")
    src.write_text(source(case, ports))
    blocked = needed(case)
    cli = files["cli"]
    base = [cli, "inspect", src, "--format", "json"]
    first = json.loads(command(folder, base, 2 if blocked else 0))
    row["blocked_codes"] = sorted(
        item["code"] for item in first["items"] if item["decision"] == "unsupported"
    )
    require(row["blocked_codes"] == blocked, "default guard")
    report = json.loads(command(folder, [*base, *SELECT]))
    selected = report["selection"]
    require(
        selected["mode"] == ("policy" if blocked else "automatic")
        and selected["pools"] == (["pool_1"] if blocked else []),
        "selected pools",
    )
    row["selection"] = selected
    passes, fails, prefix, seq, _ = CASES[case]
    row["preview"] = json.loads(
        command(
            folder,
            [
                cli,
                "compare",
                src,
                "--pool",
                "pool_1",
                "--initial",
                "down" if prefix else "up",
                "--sequence",
                seq,
                "--format",
                "json",
            ],
        )
    )
    out = folder / "kubio.toml"
    row.update(m23_contracts.convert(files, src, out, "ready", options=SELECT))
    require(
        json.loads(out.with_suffix(".json").read_bytes())
        == report | {"validation": "passed"},
        "inspect/convert mismatch",
    )
    expected_k = tomllib.loads(native(case, ports))
    pool = expected_k["upstream"]["pool_1"]
    require(
        pool.get("health_passes") == passes and pool.get("health_fails") == fails,
        "thresholds",
    )
    if blocked:
        pool["health_counting"] = POLICY
    require(
        tomllib.loads(out.read_text()) == expected_k, "K and X differ outside counting"
    )
    row["pool_matches"] = True
    row["check_sha256"] = sha(out)
    command(folder, [files["X"], "check", "-c", out])
    return src, out


def adapt(files, src, ports, row):
    # Isolate the control plane and observe events without changing apps.
    content = command(
        src.parent, [files["C"], "adapt", "--adapter", "caddyfile", "--config", src]
    )
    cfg = json.loads(content)
    (http,) = cfg["apps"]["http"]["servers"].values()
    require(
        http["listen"] == [f"{IP}:{ports['front']}"] and set(cfg) == {"apps"},
        "Caddy listener",
    )
    row["adapt_input_sha256"] = sha(src)
    row["apps_sha256"] = digest(json.dumps(cfg["apps"], sort_keys=True))
    cfg.update(CONTROL)
    path = src.parent / "server.json"
    path.write_text(json.dumps(cfg))
    row["isolated_sha256"] = sha(path)
    return path


class Session(Trial):
    def __init__(self, arm, case, path, ports, data):
        super().__init__(arm, path.parent, data)
        self.path = path
        self.example = case == "example"
        _, _, prefix, seq, n = CASES[case]
        self.series = prefix + seq
        self.state = dict.fromkeys("AB"[:n], True)
        self.count = dict.fromkeys(self.state, 0)
        self.ready = asyncio.Queue()
        del data["phases"]
        data.update(ports=ports, generation=1)

    async def origin(self, name, reader, writer):
        task = asyncio.current_task()
        self.children.add(task)
        accept = self.now()
        try:
            async with asyncio.timeout(1):
                request = await reader.readuntil(b"\r\n\r\n")
                first, *lines = request.decode("latin1").split("\r\n")
                method, path, _ = first.split()
                fields = {}
                for line in filter(None, lines):
                    k, _, v = line.partition(":")
                    fields.setdefault(k.lower(), []).append(v.strip())
                probe = path == ("/ready" if self.example else "/health")
                number = 0 if probe else int(path.removeprefix("/req/"))
                require(probe or path == f"/req/{number}" and number > 0, "request id")
                head = probe and self.example
                require(
                    method == ("HEAD" if head else "GET")
                    and "transfer-encoding" not in fields
                    and fields.get("content-length", ["0"]) == ["0"],
                    "method or body",
                )
                fields_ok = all(
                    fields.get(k, []) == ([v] if head else [])
                    for k, v in [("x-probe", "kubio"), ("x-region", "local")]
                )
                require(fields_ok, "probe fields")
                if probe:
                    self.count[name] += 1
                index = self.count[name] if probe else 0
                code = 204 if head else 200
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
                    "method": method,
                    "path": path,
                    "headers_match": fields_ok,
                    "status": code,
                }
                self.data["origins"].append(row)
                extra = "" if head else "Content-Length: 1\r\n"
                body = "" if head else name
                row["header_us"] = self.now()
                writer.write(
                    f"HTTP/1.1 {code} Test\r\n{extra}Connection: close\r\n\r\n{body}".encode()
                )
                await writer.drain()
                require(not await reader.read(1), "unexpected request bytes")
                row["eof_us"] = self.now()
                if probe and name == "A":
                    self.ready.put_nowait(index)
        except Exception as exc:  # noqa: BLE001 - no raw headers
            self.data["errors"].append(type(exc).__name__)
        finally:
            writer.close()
            self.children.discard(task)

    def client(self, number):
        if not self.example:
            return super().client(number)
        conn = http.client.HTTPConnection(IP, self.data["ports"]["front"], timeout=2)
        try:
            conn.request("GET", f"/req/{number}", headers={"Host": "policy.test"})
            res = conn.getresponse()
            body = res.read(4096)
            return res.status, body.decode() if res.status == 200 else ""
        finally:
            conn.close()

    async def sample(self, label):
        if self.arm == "C":
            status = await self.status()
        else:
            reader, writer = await asyncio.open_unix_connection(
                self.folder / ".kubio/kubio.toml.sock"
            )
            try:
                writer.write(b"status\n")
                require(await reader.readline() == b"OK\n", "status")
                body = json.loads(await reader.readline())
                status = {
                    k: body[k]
                    for k in (
                        "generation",
                        "targets",
                        "probe_policies",
                        "health_down_total",
                        "health_up_total",
                        "upstream_in_use",
                        "upstream_waiting",
                    )
                }
            finally:
                writer.close()
                await writer.wait_closed()
        self.data["snapshots"][label] = {"us": self.now(), **status}

    async def execute(self, binary):
        c = self.arm == "C"
        args = ["--config" if c else "-c", self.path.name]
        env = os.environ | {
            "HOME": str(self.folder),
            "XDG_CONFIG_HOME": str(self.folder),
            "XDG_DATA_HOME": str(self.folder),
            "NO_PROXY": "*",
            "no_proxy": "*",
        }
        self.data["run_sha256"] = sha(self.path)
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
        try:
            for i in range(1, len(self.series) + 1):
                require(await asyncio.wait_for(self.ready.get(), 2) == i, "probe index")
                await asyncio.sleep(0.024)  # Let Caddy's structured events arrive.
                await self.sample(str(i))
                await self.routes(str(i))
                await self.sample(f"{i}-after")
                require(self.count["A"] == i, "overlap")
        finally:
            if proc.returncode is None:
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 1)
            except TimeoutError:
                proc.kill()
                await proc.wait()
            self.data["exit"] = proc.returncode
            await log
            if self.children:
                await asyncio.gather(*self.children)


async def run_case(files, folder, case, row):
    n = CASES[case][-1]
    servers = []
    ports = row["ports"] = {}
    current = None

    async def accept(key, r, w):
        if current is None:
            w.close()
            return
        await current.origin(key, r, w)

    async def close():
        for server in servers:
            server.close()
            await server.wait_closed()
        servers.clear()

    async def reserve(preferred):
        for key in [*"AB"[:n], "front"]:
            srv = await asyncio.start_server(
                lambda r, w, k=key: accept(k, r, w), IP, preferred.get(key, 0)
            )
            servers.append(srv)
            ports[key] = srv.sockets[0].getsockname()[1]

    try:
        try:
            await reserve(FIXED if case == "example" else {})
        except OSError as exc:
            if case != "example" or exc.errno != errno.EADDRINUSE:
                raise
            await close()
            row["original_only"] = {}
            prepare(files, folder / "unmodified", case, FIXED, row["original_only"])
            await reserve({})
        proof = row["conversion"] = {}
        src, output = prepare(files, folder / "X", case, ports, proof)
        caddy = adapt(files, src, ports, proof)
        k = folder / "K/kubio.toml"
        k.parent.mkdir()
        k.write_text(native(case, ports))
        proof["native_sha256"] = sha(k)
        command(folder, [files["X"], "check", "-c", k])
        front = servers.pop()
        front.close()
        await front.wait_closed()
        for arm, path in [("C", caddy), ("K", k), ("X", output)]:
            data = row[arm] = {}
            current = Session(arm, case, path, ports, data)
            await asyncio.wait_for(
                current.execute(files["C" if arm == "C" else "X"]), 5
            )
            current = None
    finally:
        await close()


def preview(case, row):
    passes, fails, prefix, seq, n = CASES[case]
    result = row["preview"]
    require(
        result["initial"] == ("down" if prefix else "up")
        and result["sequence"] == seq
        and result["pool"] == "pool_1"
        and result["targets"] == n
        and result["passes"] == (passes or 1)
        and result["fails"] == (fails or 1)
        and result["schema"] == "kubio.probe-compare.v1",
        "preview input",
    )
    k, x = [states(arm, case)[len(prefix) :] for arm in "KX"]
    diff = []
    for i, (s, a, b, step) in enumerate(
        zip(seq, k, x, result["steps"], strict=True), 1
    ):
        require(step == {"step": i, "result": s, "K": a, "X": b}, "preview model")
        if a["up"] != b["up"]:
            diff.append(i)
    require(
        result["first_difference"] == (diff[0] if diff else None)
        and result["intervals"] == ([[diff[0], diff[-1]]] if diff else []),
        "difference",
    )
    return diff


def check_conversion(case, ports, row):
    codes = needed(case)
    selection = row["selection"]
    require(
        row["blocked_codes"] == codes
        and row["pool_matches"]
        and selection["mode"] == ("policy" if codes else "automatic")
        and selection["pools"] == (["pool_1"] if codes else [])
        and selection["probe_counting"] == SELECT[1]
        and len(selection["limits"]) >= 4
        and not selection["mappings"],
        "policy guard",
    )
    require(
        digest(source(case, ports)) == row["input_sha256"]
        and row["status"] == "ready"
        and row["validation"] == "passed"
        and row["exit"] == 0
        and row["mode"] == 0o600
        and row["toml_sha256"] == row["repeat_sha256"] == row["check_sha256"],
        "publication",
    )
    return preview(case, row)


def check_ledger(case, arm, row):
    passes, fails, prefix, seq, n = CASES[case]
    series = prefix + seq
    require(
        not row["errors"] and row["exit"] == 0 and row["generation"] == 1, "clean stop"
    )
    origins = row["origins"]
    users = row["clients"]
    require([r["id"] for r in users] == list(range(1, len(series) * 4 + 1)), "user ids")
    require(
        sorted(r["id"] for r in origins if r["id"])
        == [r["id"] for r in users if r["status"] == 200],
        "receipts",
    )
    probe_path = "/ready" if case == "example" else "/health"
    ok = 204 if case == "example" else 200
    for r in origins:
        require(
            r["accept_us"] <= r["rx_us"] <= r["header_us"] <= r["eof_us"]
            and r["headers_match"]
            and r["target"] in "AB"[:n]
            and r["path"] == (probe_path if r["probe"] else f"/req/{r['id']}")
            and r["method"] == ("HEAD" if r["probe"] and case == "example" else "GET"),
            "wire",
        )
    probes = [r for r in origins if r["probe"] and r["target"] == "A"]
    other = [r for r in origins if r["probe"] and r["target"] == "B"]
    require(bool(other) == (n == 2) and all(r["status"] == ok for r in other), "B")
    after = 0
    outcomes = ""
    targets = []
    transitions = []
    reason = "initial"
    policy = POLICY if arm == "X" and needed(case) else "consecutive"
    model = states(arm, case)
    for i, (s, probe, step) in enumerate(zip(series, probes, model, strict=True), 1):
        pre, post = (row["snapshots"][k] for k in (str(i), f"{i}-after"))
        require(
            after < probe["rx_us"]
            and probe["probe"] == i
            and probe["status"] == (ok if s == "S" else 503)
            and probe["eof_us"] <= pre["us"],
            "serial completion",
        )
        after = post["us"]
        healthy = pre["targets"][0][0]
        require(
            pre["targets"] == post["targets"] == [[step["up"], True][:n]],
            f"{case} {arm} step {i}",
        )
        sign = "+" if healthy else "-"
        if sign != ("+" + outcomes)[-1]:
            transitions.append(i)
            reason = "probe_success" if healthy else "probe_failure"
        outcomes += sign
        if arm != "C":
            for sample in (pre, post):
                (policy_row,) = sample["probe_policies"]
                observed = policy_row["targets"][0]
                sofar = series[:i]
                require(
                    sample["generation"] == 1
                    and not sample["upstream_waiting"]
                    and not sample["upstream_in_use"]
                    and policy_row["health_counting"] == policy
                    and policy_row["passes"] == (passes or 1)
                    and policy_row["fails"] == (fails or 1)
                    and observed["transition"] == reason
                    and observed["progress"] == step["progress"]
                    and observed["successes"] == len(sofar.rsplit("F", 1)[-1])
                    and observed["failures"] == len(sofar.rsplit("S", 1)[-1])
                    and sample["health_down_total"] == (len(transitions) + 1) // 2
                    and sample["health_up_total"] == len(transitions) // 2,
                    "management",
                )
        group = users[4 * (i - 1) : 4 * i]
        available = ("A" if healthy else "") + ("B" if n == 2 else "")
        require({r["target"] for r in group} == set(available or [""]), "routed set")
        for user in group:
            require(
                user["label"] == str(i)
                and pre["us"] <= user["start_us"] <= user["end_us"] <= after,
                "observation window",
            )
            calls = [r for r in origins if r["id"] == user["id"]]
            if available:
                (call,) = calls
                require(
                    user["status"] == call["status"] == 200
                    and user["target"] == call["target"]
                    and user["start_us"]
                    <= call["rx_us"]
                    <= call["header_us"]
                    <= user["end_us"],
                    "receiver",
                )
            else:
                require(user["status"] == 503 and not calls, "sole target excluded")
        targets.append("".join(r["target"] for r in group) or "503x4")
    if arm == "C":
        for event, i in zip(row["events"], transitions, strict=True):
            require(
                event["target"] == "A"
                and event["healthy"] == (outcomes[i - 1] == "+")
                and probes[i - 1]["header_us"]
                <= event["us"]
                <= row["snapshots"][str(i)]["us"],
                "event order",
            )
    require(not prefix or outcomes[0] == "-", "exclusion precondition")
    return {
        "observed": outcomes[len(prefix) :],
        "users": targets[len(prefix) :],
        "transitions": [i - len(prefix) for i in transitions if i > len(prefix)],
        "received": sum(bool(r["id"]) for r in origins),
    }


def audit(raw):
    require(set(raw) == CASES.keys(), "case coverage")
    cases = {}
    for case, row in raw.items():
        ports = row["ports"]
        proof = row["conversion"]
        diff = check_conversion(case, ports, proof)
        require(
            all(row[arm]["ports"] == ports for arm in "CKX")
            and proof["input_sha256"] == proof["adapt_input_sha256"]
            and proof["isolated_sha256"] == row["C"]["run_sha256"]
            and digest(native(case, ports))
            == proof["native_sha256"]
            == row["K"]["run_sha256"]
            and proof["toml_sha256"] == row["X"]["run_sha256"],
            "launch",
        )
        observations = {arm: check_ledger(case, arm, row[arm]) for arm in "CKX"}
        c, k, x = (observations[a] for a in "CKX")
        require(
            c["observed"] == x["observed"]
            and c["transitions"] == x["transitions"]
            and diff
            == [
                i
                for i, (a, b) in enumerate(
                    zip(k["observed"], x["observed"], strict=True), 1
                )
                if a != b
            ],
            "live vs preview",
        )
        cases[case] = {"sequence": CASES[case][3], "different": diff, **observations}
    extra = cases.pop("example")
    ports = raw["example"]["ports"]
    extra["original_ports"] = ports == FIXED
    if ports != FIXED:
        check_conversion("example", FIXED, raw["example"]["original_only"])
    steps = sum(len(CASES[k][2] + CASES[k][3]) for k in cases)
    solved = sorted(k for k, v in cases.items() if v["different"])
    require(steps == 63 and len(cases) == 11 and len(solved) == 6, "baseline coverage")
    return {
        "cases": cases,
        "example": extra,
        "resolved": solved,
        "steps": steps,
        "requests_per_server": steps * 4,
        "received": {
            arm: sum(row[arm]["received"] for row in cases.values()) for arm in "CKX"
        },
    }


def replay(path):
    seal = path.with_suffix(".plan.json")
    spec = json.loads(seal.read_bytes())
    data = json.loads(path.read_bytes())
    require(
        plan(spec["sha256"], spec["executables"]) == spec
        and data["plan_sha256"] == sha(seal)
        and 0 < data["elapsed_s"] < CAP,
        "plan or time",
    )
    print(json.dumps(audit(data["runs"]), sort_keys=True))


async def execute(files, raw):
    for case in CASES:
        data = raw[case] = {}
        with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
            await run_case(files, Path(tmp), case, data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("cli", "caddy", "kubio", "output", "audit"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.audit:
        return replay(args.audit)
    start = time.monotonic()
    files = {
        "C": args.caddy.resolve(),
        "X": args.kubio.resolve(),
        "cli": args.cli.resolve(),
    }
    path = args.output
    seal = path.with_suffix(".plan.json")
    spec = plan(
        {k: sha(p) for k, p in files.items()}, {k: str(p) for k, p in files.items()}
    )
    require(not path.exists(), "new output")
    if args.dry_run:
        save(seal, spec)
        print(json.dumps(spec))
        return
    require(spec == json.loads(seal.read_bytes()), "dry run required")
    data = {"plan_sha256": sha(seal), "runs": {}}
    try:
        asyncio.run(asyncio.wait_for(execute(files, data["runs"]), CAP - 5))
    finally:
        data["elapsed_s"] = time.monotonic() - start
        save(path, data)
    replay(path)


if __name__ == "__main__":
    main()
