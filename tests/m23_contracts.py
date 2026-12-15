"""Differential replay with the exact Caddyfile supplied to both the CLI and Caddy.

Use --cli EXE --kubio EXE --output PATH [--variants] --dry-run, then omit
--dry-run. Use --audit PATH for an offline replay. The old hand-written TOML
is not an input. The historical site/stream oracles and their cases stay intact.
"""

import argparse
import base64
import contextlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from unittest.mock import patch

import m22_sites as sites
import m22_sites_cases as cases
import m22_streams as streams
from m22_streams import require, sha
from m23_contract_variants import REFERENCE, TIMEOUT, VARIANTS, fixture

import tls

ROOT = Path(__file__).resolve().parents[1]
PRIOR = ROOT / "bench/results/m22_5/checks-summary.json"
IP = "127.0.0.1"
STREAM_IDS = [
    f"stream-{kind}-{mode}"
    for kind in streams.PATHS
    for mode in ("deny", "live", "cancel", "reload")
]


def read(path):
    return json.loads(path.read_bytes())


def write(path, data):
    with path.open("x") as out:
        json.dump(data, out, indent=2, allow_nan=False)
        out.write("\n")


def plan(files, variants):
    prior = read(PRIOR)
    roles = {key: sha(path) for key, path in files.items()}
    require(
        roles["C"] == prior["binaries"]["C"] == streams.C_SHA
        and roles["X"] == prior["binaries"]["X"],
        "M22.5 reference binaries required",
    )
    inputs = [
        PRIOR,
        *(Path(f.__file__) for f in (sites, cases, streams, tls)),
        Path(__file__),
        Path(__file__).with_name("m23_contract_variants.py"),
        sites.HERE / "Caddyfile.in",
        streams.SITE / "Caddyfile.in",
        *sorted((sites.HERE / "public").rglob("*")),
    ]
    return {
        "schema": "m23-contracts-1",
        "variants": variants,
        "cap_s": 120,
        "estimate_s": {
            "setup_and_conversion": 35 if variants else 15,
            "warmup": 0,
            "interaction": 45 if variants else 25,
            "cleanup": 10,
        },
        "sha256": roles,
        "source_sha256": {
            str(p.resolve().relative_to(ROOT)): sha(p) for p in inputs if p.is_file()
        },
        "baseline": {arm: prior["contracts"][arm] for arm in "CX"},
        "tests": list(VARIANTS) if variants else ["original", "streams", REFERENCE],
        "stream_ids": STREAM_IDS,
        "site_ids": list(cases.CASES),
        "normalization": sites.DIFFERENCES,
    }


def protected(data, secret):
    require(
        not any(x in data for x in (*secret, b"PRIVATE KEY-----", b"$argon2id$")),
        "credential disclosure",
    )


def private(path, data):
    with path.open("xb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(data)


def verify_deadline(diag, text):
    target = TIMEOUT.strip()
    start = text.index(target)
    loc = diag["location"]
    require(
        diag["decision"] == "unsupported"
        and "P16" in diag["feature_ids"]
        and diag["code"] == "probe_deadline"
        and diag["reason"]
        and diag["remedy"]
        and diag["verify"]
        and loc["line"] == text[:start].count("\n") + 1
        and loc["column"] == start - text.rindex("\n", 0, start)
        and text[loc["start"] : loc["end"]] == target,
        "wrong probe diagnostic",
    )


def convert(files, source, out, expected, options=(), secret=()):
    # The isolated runner never copies a historical TOML into the work directory.
    report = out.with_suffix(".json")
    cmd = [
        files["cli"],
        "convert",
        source,
        "--format",
        "json",
        "--out",
        out,
        "--report",
        report,
        "--kubio",
        files["X"],
        *options,
    ]
    original = sha(source)
    proc = subprocess.run(
        cmd, check=False, cwd=source.parent, capture_output=True, timeout=12
    )
    protected(proc.stdout + proc.stderr, secret)
    ok = expected == "ready"
    require(
        proc.returncode == (0 if ok else 2)
        and proc.stdout == report.read_bytes()
        and stat.S_IMODE(report.stat().st_mode) == 0o600,
        "report missing, unsafe or inconsistent",
    )
    body = json.loads(proc.stdout)
    require(
        body["status"] == expected
        and body["validation"] == ("passed" if ok else "not_run")
        and sha(source) == original
        and out.exists() == ok,
        "incorrect migration decision",
    )
    row = {
        "input_sha256": original,
        "report_sha256": sha(report),
        "status": body["status"],
        "validation": body["validation"],
        "exit": proc.returncode,
    }
    if expected == "unsupported":
        (diag,) = [v for v in body["items"] if v["code"] == "probe_deadline"]
        verify_deadline(diag, source.read_text())
        row["diagnostic"] = diag
    if ok:
        row["toml_sha256"] = sha(out)
        row["mode"] = stat.S_IMODE(out.stat().st_mode)
        require(row["mode"] == 0o600, "unsafe config permissions")
        duplicate = out.with_suffix(".repeat.toml")
        replay = report.with_suffix(".repeat.json")
        cmd[cmd.index("--out") + 1] = duplicate
        cmd[cmd.index("--report") + 1] = replay
        proc = subprocess.run(
            cmd, cwd=source.parent, capture_output=True, check=True, timeout=12
        )
        protected(proc.stdout + proc.stderr, secret)
        require(
            proc.stdout == replay.read_bytes() == report.read_bytes()
            and duplicate.read_bytes() == out.read_bytes()
            and stat.S_IMODE(duplicate.stat().st_mode) == 0o600,
            "non-deterministic conversion",
        )
        row["repeat_sha256"] = sha(duplicate)
        duplicate.unlink()
        replay.unlink()
    return row


def command(binary, args, env, base):
    subprocess.run(
        [binary, *args], env=env, cwd=base, capture_output=True, check=True, timeout=4
    )


@contextlib.contextmanager
def running(arm, binary, cfg, proof, run, secret=()):
    """Validate exact installed bytes. Never capture checker output in the evidence."""
    base = cfg.parent
    env = dict(
        os.environ,
        HOME=str(base),
        XDG_CONFIG_HOME=str(base / "cfg"),
        XDG_DATA_HOME=str(base / "data"),
        NO_PROXY="*",
        no_proxy="*",
    )
    caddy = arm == "C"
    args = (
        ["--config", cfg.name, "--adapter", "caddyfile"] if caddy else ["-c", cfg.name]
    )
    key = "input_sha256" if caddy else "toml_sha256"

    def apply(candidate, record, action):
        if candidate != cfg:
            candidate.replace(cfg)
        command(binary, ["validate" if caddy else "check", *args], env, base)
        record[f"{arm}_{action}_sha256"] = sha(cfg)
        require(record[key] == record[f"{arm}_{action}_sha256"], "changed config bytes")
        record[f"{arm}_check_exit"] = 0

    def reload(candidate, record):
        extra = ["--address", f"{IP}:{run['ports']['ADMIN']}"] if caddy else []
        apply(candidate, record, "reload")
        command(binary, ["reload", *args, *extra], env, base)

    with tempfile.TemporaryFile(dir=base) as log:
        apply(cfg, proof, "run")
        child = subprocess.Popen(
            [binary, "run", *args], cwd=base, env=env, stdout=log, stderr=log
        )
        try:
            yield child, reload
        finally:
            child.terminate()
            try:
                run["exit"] = child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                run["exit"] = child.wait(timeout=1)
            log.seek(0)
            protected(log.read(), secret)
            run["leaked"] = False
            run["control_removed"] = not (base / ".kubio/kubio.toml.sock").exists()


def check_identity(row, action):
    require(
        row["C_check_exit"] == row["X_check_exit"] == row["exit"] == 0
        and row["validation"] == "passed"
        and row["mode"] == 0o600
        and row["status"] == "ready"
        and row["input_sha256"] == row[f"C_{action}_sha256"]
        and row["repeat_sha256"] == row["toml_sha256"] == row[f"X_{action}_sha256"],
        "unverified deployment",
    )


def blocked(base, files, data):
    # M22's probe-only deadline cannot be mapped to a general proxy timeout.
    port, a, b = tls.ports(3)
    text, root, _ = fixture("original", port, {"A": a, "B": b})
    source = base / "Caddyfile"
    private(source, text.encode())
    shutil.copytree(sites.HERE / "public", base / root)
    for mode, opts in (("auto", ()), ("mapped", ("--root", base / root))):
        data[mode] = convert(
            files, source, base / (mode + ".toml"), "unsupported", opts
        )
    data["port"], data["origins"] = port, {"A": a, "B": b}


def sites_pair(base, files, name, result):
    with contextlib.ExitStack() as stack:
        servers = {k: stack.enter_context(sites.origin(k, [])) for k in "AB"}
        ports = {k: v.server_port for k, v in servers.items()}
        (port,) = tls.ports(1)
        text, assets, expected = fixture(name, port, ports)
        source = base / "Caddyfile"
        private(source, text.encode())
        shutil.copytree(sites.HERE / "public", base / assets)
        target = base / "out/kubio.toml"
        target.parent.mkdir()
        proof = result["conversion"] = convert(files, source, target, "ready")
        result["port"], result["origins"] = port, ports
        result["traces"] = {}

        @contextlib.contextmanager
        def start(binary, arm, config, folder, listen, meta):
            path = source if arm == "C" else target
            require(sha(path) == config, "wrong site input")
            with running(arm, binary, path, proof, meta) as (process, _):
                meta["validation"] = {"exit": proof[f"{arm}_check_exit"]}

                def ready():
                    require(process.poll() is None, "HTTP startup")
                    with socket.socket() as sock:
                        sock.settimeout(0.2)
                        return sock.connect_ex((IP, listen)) == 0

                sites.later(ready, "HTTP startup")
                yield

        for arm, path in (("C", source), ("X", target)):
            log = []
            for server in servers.values():
                server.log = log
                server.ready = True
            # Only replace the fixture supplier and process launcher. exercise
            # sends exactly the old requests, including two probes per transition.
            raw = {
                "arms": arm,
                "policy": sites.DIFFERENCES,
                "expected": expected,
                "origins": ports,
                "ledger": log,
                "runs": {},
            }
            with (
                patch.object(sites, "render", return_value=sha(path)),
                patch.object(sites, "start", start),
                patch.object(sites, "CASES", expected),
            ):
                sites.exercise(files[arm], arm, port, base, servers, log, raw)
            result["traces"][arm] = {"ledger": log, "server": raw["runs"][arm]}


def score_sites(name, result):
    proof = result["conversion"]
    check_identity(proof, "run")
    text, _, expected = fixture(name, result["port"], result["origins"])
    require(sites.sha(text.encode()) == proof["input_sha256"], "changed Caddyfile")
    outcomes = {}
    # Both implementations bind the same port in succession. Audit separately
    # because M22 requires disjoint ports within one trace. No oracle changes.
    for arm, digest in (("C", proof["input_sha256"]), ("X", proof["toml_sha256"])):
        trace = result["traces"][arm]
        server = trace["server"]
        require(
            server["port"] == result["port"] and server["control_removed"],
            "site port or cleanup",
        )
        raw = {
            "arms": arm,
            "policy": sites.DIFFERENCES,
            "expected": expected,
            "origins": result["origins"],
            "ledger": trace["ledger"],
            "runs": {arm: server},
        }
        with (
            patch.object(sites, "ARMS", arm),
            patch.object(sites, "render", return_value=digest),
            patch.object(sites, "CASES", expected),
        ):
            for case, row in sites.audit(raw).items():
                outcomes.setdefault(case, {})[arm] = row[arm]["pass"]
    return outcomes


def streams_pair(base, files, result):
    from argon2.low_level import Type, hash_secret

    tls.openssl(base)
    ca = base / "ca.pem"
    ports = dict(zip(("HTTP", "TLS", "ADMIN"), tls.ports(3), strict=True))
    shared = {"ports": ports}
    versions = result["generations"] = {}
    result["runs"] = {}
    # Only substitute the credential in the test fixture. Never give any
    # password or PHC to a subprocess as a command-line argument.
    template = (streams.SITE / "Caddyfile.in").read_text()
    identity = re.search(r"(?m)^\s*(\S+)\s+(\$argon2id\$\S+)\s*$", template)
    user, original = identity.groups()
    password = secrets.token_hex(20).encode()
    invalid = secrets.token_hex(20).encode()
    phc = hash_secret(password, secrets.token_bytes(16), 1, 8192, 1, 32, Type.ID)

    def basic(value):
        return b"Basic " + base64.b64encode(user.encode() + b":" + value)

    auth, bad = basic(password), basic(invalid)
    secret = (password, invalid, auth[6:], bad[6:], phc, phc.split(b"$")[-1])
    (base / "out").mkdir()
    inputs = {}
    with (
        streams.origins(shared) as (release, cancelled),
        patch.object(streams, "AUTH", auth.decode()),
        patch.object(streams, "BAD", bad.decode()),
    ):
        for gen, config in (("v1", "kubio.toml"), ("v2", "next.toml")):
            source = base / ("Caddyfile." + gen)
            target = base / "out" / config
            rendered = streams.render(streams.SITE / "Caddyfile.in", ports, gen)
            private(source, rendered.replace(original, phc.decode()).encode())
            inputs[gen] = {"C": source, "X": target}
            auto = convert(
                files, source, base / f"{gen}.toml", "mapping_required", secret=secret
            )
            mapped = convert(
                files,
                source,
                target,
                "ready",
                ("--http-listen", f"{IP}:{ports['HTTP']}"),
                secret,
            )
            require(phc in target.read_bytes(), "lost account hash")
            versions[gen] = {"auto": auto, "mapped": mapped}
        for arm in "CX":
            for event in (*release.values(), *cancelled.values()):
                event.clear()
            shared["origin"] = []
            run = result["runs"][arm] = {
                "ports": ports,
                "origin": shared["origin"],
                "clients": {},
            }
            with running(
                arm,
                files[arm],
                inputs["v1"][arm],
                versions["v1"]["mapped"],
                run,
                secret,
            ) as (child, reload):

                def ready():
                    require(child.poll() is None, "TLS startup")
                    with tls.tls(ports["TLS"], streams.HOST, ca) as sock:
                        return sock.version()

                def publish(arm=arm):
                    reload(inputs["v2"][arm], versions["v2"]["mapped"])

                run["tls"] = tls.wait_for(ready, 2)
                if arm == "X":
                    code, location, body = tls.plain(
                        ports["HTTP"], streams.HOST, streams.PATHS["sse"]
                    )
                    run["http_probe"] = [code, location, len(body), len(run["origin"])]
                streams.exercise(run, ca, publish, release, cancelled)
            for call in run["origin"]:
                # The fixed WebSocket handshake request nonce is not an assertion.
                call["headers"] = [
                    pair for pair in call["headers"] if pair[0] != "sec-websocket-key"
                ]
        protected(json.dumps(result).encode(), secret)


def check_blocked(data, expected, source_hash):
    require(
        data["exit"] == 2
        and data["status"] == expected
        and data["validation"] == "not_run"
        and "toml_sha256" not in data
        and data["input_sha256"] == source_hash,
        "unsafe blocked conversion",
    )


def score(name, data):
    if name == "original":
        text, _, expected = fixture(name, data["port"], data["origins"])
        for mode in ("auto", "mapped"):
            check_blocked(data[mode], "unsupported", sites.sha(text.encode()))
            verify_deadline(data[mode]["diagnostic"], text)
        return {case: {"status": "blocked", "feature": "P16"} for case in expected}
    if name == "streams":
        for gen, action in (("v1", "run"), ("v2", "reload")):
            settings = data["generations"][gen]
            check_identity(settings["mapped"], action)
            check_blocked(
                settings["auto"], "mapping_required", settings["mapped"]["input_sha256"]
            )
        require(
            data["runs"]["C"]["ports"] == data["runs"]["X"]["ports"], "stream ports"
        )
        tls_port = data["runs"]["X"]["ports"]["TLS"]
        redirect = f"https://{streams.HOST}:{tls_port}{streams.PATHS['sse']}"
        require(
            data["runs"]["X"]["http_probe"] == [308, redirect, 0, 0],
            "unsafe mapped HTTP",
        )
        outcomes = streams.cases(
            {"runs": data["runs"], "plan": {"sha256": dict.fromkeys("CX")}}
        )
        require(set(outcomes) == set(STREAM_IDS), "stream set")
    else:
        outcomes = score_sites(name, data)
    return {
        case: {**values, "status": "passed" if all(values.values()) else "failed"}
        for case, values in outcomes.items()
    }


def summary(results):
    return {
        name: {
            status: sum(row["status"] == status for row in result["cases"].values())
            for status in ("passed", "blocked", "failed", "not_run")
        }
        for name, result in results.items()
    }


def execute(output, files, expected, started):
    results = {}
    raw = {"plan_sha256": sha(output.with_suffix(".plan.json")), "results": results}

    def expired(*_):
        raise TimeoutError

    deadline = expected["cap_s"] - expected["dry_s"] - 5
    require(deadline > time.monotonic() - started, "time exhausted")
    old = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, deadline - (time.monotonic() - started))
    try:
        for name in expected["tests"]:
            start = time.monotonic()
            data = {}
            result = results[name] = {}
            try:
                with tempfile.TemporaryDirectory(
                    dir=os.environ["KUBIO_WORK"], prefix="d."
                ) as folder:
                    path = Path(folder)
                    if name == "original":
                        blocked(path, files, data)
                    elif name == "streams":
                        streams_pair(path, files, data)
                    else:
                        sites_pair(path, files, name, data)
                result["cases"] = score(name, data)
                result["data"] = data
            except Exception as error:  # noqa: BLE001 - secret boundary
                # Do not persist exception text or unchecked data, even on partial failure.
                frames = traceback.extract_tb(error.__traceback__)
                result["failure"] = {
                    "kind": type(error).__name__,
                    "where": [f"{Path(f.filename).name}:{f.lineno}" for f in frames],
                }
                names = (
                    STREAM_IDS
                    if name == "streams"
                    else [VARIANTS[name][0]]
                    if name in VARIANTS
                    else cases.CASES
                )
                result["cases"] = {case: {"status": "not_run"} for case in names}
                if time.monotonic() - started >= deadline:
                    break
            finally:
                result["elapsed_s"] = time.monotonic() - start
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        raw["summary"] = summary(results)
        raw["elapsed_s"] = time.monotonic() - started + expected["dry_s"]
        write(output, raw)


def audit(output):
    raw = read(output)
    seal = output.with_suffix(".plan.json")
    expected = read(seal)
    require(
        sha(seal) == raw["plan_sha256"]
        and expected["tests"]
        == (
            list(VARIANTS)
            if expected["variants"]
            else ["original", "streams", REFERENCE]
        )
        and expected["site_ids"] == list(cases.CASES)
        and expected["stream_ids"] == STREAM_IDS
        and expected["normalization"] == sites.DIFFERENCES
        and 0 < expected["dry_s"] < raw["elapsed_s"] <= expected["cap_s"] <= 120
        and list(raw["results"]) == expected["tests"],
        "wrong plan, incomplete or over time",
    )
    for role in "CX":
        require(expected["sha256"][role] == read(PRIOR)["binaries"][role], "reference")
    for path, digest in expected["source_sha256"].items():
        require(sha(ROOT / path) == digest, "input drift")
    require(raw["summary"] == summary(raw["results"]), "stale summary")
    print(json.dumps(raw["summary"]))
    for name, result in raw["results"].items():
        require("failure" not in result, "execution error")
        matrix = score(name, result["data"])
        require(result["cases"] == matrix, "stale case result")
        require(
            not any(row["status"] == "failed" for row in matrix.values()),
            "response mismatch",
        )


def main():
    started = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--audit", type=Path)
    mode.add_argument("--output", type=Path)
    parser.add_argument("--cli", type=Path)
    parser.add_argument("--kubio", type=Path)
    parser.add_argument("--caddy", type=Path, default=Path("/usr/bin/caddy"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--variants", action="store_true")
    args = parser.parse_args()
    require(__debug__, "assertions required")
    if args.audit:
        return audit(args.audit)
    require(
        args.kubio and args.cli and not args.output.exists(),
        "new output and executables required",
    )
    files = {
        "C": args.caddy.resolve(),
        "X": args.kubio.resolve(),
        "cli": args.cli.resolve(),
    }
    seal = args.output.with_suffix(".plan.json")
    expected = plan(files, args.variants)
    require(sum(expected["estimate_s"].values()) < expected["cap_s"], "plan too long")
    if args.dry_run:
        expected["dry_s"] = time.monotonic() - started
        write(seal, expected)
        print(json.dumps(expected["estimate_s"]))
        return
    expected["dry_s"] = read(seal)["dry_s"]
    require(read(seal) == expected, "run --dry-run with identical arguments")
    execute(args.output, files, expected, started)
    audit(args.output)


if __name__ == "__main__":
    try:
        main()
    except Exception as failure:  # noqa: BLE001 - secret boundary
        print("M23 contract audit failed", type(failure).__name__, file=sys.stderr)
        sys.exit(1)
