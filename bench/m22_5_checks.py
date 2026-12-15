"""Seal, run and independently replay the short M22.5 functional suites.

Use L1 OUT --dry-run, L1 OUT, compat OUT --dry-run, compat OUT, audit OUT.
OUT is a dedicated directory. Both cargo test matrices must be precompiled.
"""

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from experiment import digest, exclusive
from m8_report import require

BASE = Path("bench/results/m22")
LIMITS = {"L1": 30, "compat": 90}
STRUCTURED = {
    "sites": "m22_sites",
    "streams": "m22_streams",
    "mux": "m21_mux",
    "rehearsal": "m21_rehearsal",
    "edges": "m21_edges",
    "drain": "m21_drain",
    "ops": "m21_ops",
}
CHALLENGES = ("http-01", "tls-alpn-01")
# Separate DNS, CA, credentials and ports per challenge. Each child reuses
# the original test, including its real 22-second certificate lifetime.
PEBBLE_TEST = """import sys, tempfile
from pathlib import Path
sys.path.insert(0, 'tests')
import tls
with tempfile.TemporaryDirectory() as tmp:
    tls.test_pebble(Path(tmp), sys.argv[1])
"""


def read(file):
    return json.loads(file.read_bytes())


def save(file, data):
    with file.open("x") as f:
        json.dump(data, f, indent=2, allow_nan=False)
        f.write("\n")


def sources():
    files = [
        Path("Cargo.toml"),
        Path("Cargo.lock"),
        Path("rust-toolchain.toml"),
        Path("bench/m22_5_checks.py"),
        Path("bench/m18_mux.py"),
        Path("bench/rust-origin/Cargo.toml"),
        Path("bench/rust-origin/Cargo.lock"),
        Path("bench/rust-origin/src/main.rs"),
        Path("bench/rust-origin/tests/loopback.rs"),
        Path("tests/integration.rs"),
        Path("tests/m21_origin.patch"),
        Path("examples/operations.toml"),
        *sorted(Path("src").rglob("*.rs")),
        *sorted(Path("tests").glob("*.py")),
        *(p for p in sorted(Path("examples/m22").rglob("*")) if p.is_file()),
    ]
    return {str(p): digest(p) for p in files}


def commands(level, work, dest, paths):
    py = ["python3", "-B"]
    if level == "L1":
        cargo = [
            "cargo",
            "test",
            "--workspace",
            "--locked",
            "--offline",
            "--target-dir",
        ]
        return {
            "cargo-X": [*cargo, str(work / "target-X")],
            "cargo-lean": [*cargo, str(work / "target-lean"), "--no-default-features"],
            "cargo-origin": [
                "cargo",
                "test",
                "--locked",
                "--offline",
                "--manifest-path",
                "bench/rust-origin/Cargo.toml",
                "--target-dir",
                str(work / "target-origin"),
            ],
            "config": [*py, "tests/m22_config.py"],
            "core": [*py, "tests/core.py"],
            "docs": [*py, "tests/docs.py"],
            "files": [*py, "tests/files.py"],
            "tls": [*py, "tests/tls.py", "--h2"],
            "http3": [*py, "tests/http3.py"],
            "grpc": [*py, "tests/proxy_grpc.py"],
        }
    cmds = {
        name: [*py, f"tests/{script}.py", "--output", str(dest / f"{name}.json")]
        for name, script in STRUCTURED.items()
    }
    for name, b, x in (("sites", "--before", "--kubio"), ("streams", "--b", "--x")):
        cmds[name].extend([b, paths["B"], x, paths["X"], "--caddy", paths["C"]])
    for name in ("proxy", "reload"):
        cmds[name] = [*py, f"tests/{name}.py"]
    for name in CHALLENGES:
        cmds[name] = [*py, "-c", PEBBLE_TEST, name]
    return cmds


def plan(level, dest):
    work = Path(os.environ["KUBIO_WORK"]).resolve()
    paths = {
        "X": Path(os.environ["KUBIO"]),
        "lean": Path(os.environ["KUBIO_LEAN"]),
        "C": Path(os.environ.get("CADDY", "/usr/bin/caddy")),
    }
    if level == "compat":
        paths.update(
            B=work / "kubio-B",
            origin=work / "origin20-target/release/rust-origin",
            fault=Path(
                os.environ.get(
                    "M21_ORIGIN", work / "m21-origin-target/release/rust-origin"
                )
            ),
            pebble=Path(os.environ["PEBBLE"]),
            dns=Path(os.environ["CHALLTESTSRV"]),
        )
    binaries = {k: digest(p) for k, p in paths.items()}
    paths = {k: str(v.resolve()) for k, v in paths.items()}
    pinned = read(BASE / "decision.json")["arms"]
    require(binaries["X"] != binaries["lean"], "lean and default are identical")
    for k in ("C", "B"):
        if k in binaries:
            require(binaries[k] == pinned[k], "different M22 reference " + k)
    estimate = {
        "prepare": 2,
        "warmup": 0,
        "checks": 20 if level == "L1" else 33,
        "parallel_acme": 0 if level == "L1" else 50,
        "cleanup": 3,
    }
    require(sum(estimate.values()) <= LIMITS[level], "plan exceeds budget")
    return {
        "level": level,
        "cap_s": LIMITS[level],
        "estimate_s": estimate,
        "work": str(work),
        "output": str(dest),
        "paths": paths,
        "binaries": binaries,
        "sources": sources(),
        "commands": commands(level, work, dest, paths),
    }


def env():
    return {**os.environ, "PYTHONPATH": "bench", "PYTHONDONTWRITEBYTECODE": "1"}


def seals(dest, level):
    return {
        name: digest(dest / f"{name}.plan.json")
        for name in STRUCTURED
        if level == "compat"
    }


def contract_plan(dest, name, binaries):
    original = read(BASE / f"{name}.plan.json")
    original["sha256"] = {k: binaries[k] for k in "BCX"}
    require(
        read(dest / f"{name}.plan.json") == original, "changed M22 contract " + name
    )


def batch(names, cmds, dest, cutoff, records):
    # Shared monotonic deadline. Never restart a failed or interrupted batch.
    children = {}
    start = time.monotonic()
    try:
        for name in names:
            require(time.monotonic() < cutoff, "phase deadline")
            with (dest / f"{name}.log").open("xb") as log:
                children[name] = subprocess.Popen(
                    cmds[name],
                    env=env(),
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
        for proc in children.values():
            proc.wait(timeout=max(0, cutoff - time.monotonic()))
    except BaseException:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for proc in children.values():
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, sig)
            if sig == signal.SIGTERM:
                time.sleep(0.4)
        for proc in children.values():
            proc.wait()
        raise
    finally:
        records.append(
            {
                "elapsed_s": time.monotonic() - start,
                "codes": {k: v.returncode for k, v in children.items()},
                "logs": {k: digest(dest / f"{k}.log") for k in children},
            }
        )


def batches(cmds):
    groups = [[k] for k in cmds if k not in CHALLENGES]
    if CHALLENGES[0] in cmds:
        groups.append(list(CHALLENGES))
    return groups


def run(level, dest, dry):
    started = time.monotonic()
    dest.mkdir(parents=True, exist_ok=True)
    seal = dest / f"{level}.dry"
    output = dest / f"{level}.elapsed"
    require(not output.exists(), "attempt already recorded")
    spec = plan(level, dest)
    cmds = spec["commands"]
    for name in cmds:
        for suffix in ("log", "json"):
            require(not (dest / f"{name}.{suffix}").exists(), "fresh output required")
    if dry:
        require(not seal.exists(), "plan exists")
        for name, cmd in cmds.items():
            if name in STRUCTURED:
                subprocess.run(
                    [*cmd, "--dry-run"],
                    env=env(),
                    check=True,
                    stdout=subprocess.DEVNULL,
                )
        if level == "compat":
            for name in ("sites", "streams"):
                contract_plan(dest, name, spec["binaries"])
        spec["seals"] = seals(dest, level)
        spec["dry_s"] = time.monotonic() - started
        save(seal, spec)
        print(level, spec["estimate_s"], "cap", spec["cap_s"])
        return
    spec["seals"] = seals(dest, level)
    spec["dry_s"] = read(seal)["dry_s"]
    require(0 < spec["dry_s"] <= LIMITS[level], "dry-run time")
    require(spec == read(seal), "changed dry-run inputs")
    cutoff = started + LIMITS[level] - spec["dry_s"] - spec["estimate_s"]["cleanup"]
    rows = []
    result = {"plan_sha256": digest(seal), "batches": rows}
    try:
        for group in batches(cmds):
            batch(group, cmds, dest, cutoff, rows)
            print(group, rows[-1]["codes"], round(rows[-1]["elapsed_s"], 3), flush=True)
    finally:
        result["elapsed_s"] = time.monotonic() - started + spec["dry_s"]
        save(output, result)
        print(level, result["elapsed_s"], "seconds")
    verify_run(dest, level)


def verify_run(dest, level):
    seal = dest / f"{level}.dry"
    p = read(seal)
    rec = read(dest / f"{level}.elapsed")
    require(rec["plan_sha256"] == digest(seal) and p["level"] == level, "plan mismatch")
    require(
        p["seals"] == seals(dest, level) and p["sources"] == sources(), "input drift"
    )
    cmds = commands(level, Path(p["work"]), Path(p["output"]), p["paths"])
    groups = batches(cmds)
    require(
        cmds == p["commands"] and len(groups) == len(rec["batches"]),
        "incomplete checks",
    )
    spent = p["dry_s"]
    require(0 < spent <= LIMITS[level], "dry-run time")
    for names, row in zip(groups, rec["batches"], strict=True):
        require(row["codes"] == dict.fromkeys(names, 0), f"test failure {names}")
        require(
            row["logs"] == {k: digest(dest / f"{k}.log") for k in names}, "log mismatch"
        )
        require(row["elapsed_s"] > 0, "batch time")
        spent += row["elapsed_s"]
    require(spent <= rec["elapsed_s"] <= p["cap_s"] == LIMITS[level], "suite budget")
    return p["binaries"], rec["elapsed_s"]


def evidence(dest, binaries):
    caps = read(BASE / "decision.json")["arms"]
    require(all(binaries[k] == caps[k] for k in "BC"), "wrong reference")
    for name, script in STRUCTURED.items():
        file = dest / f"{name}.json"
        spec = read(dest / f"{name}.plan.json")
        row = read(file)
        if name == "sites":
            require(
                list(row["cases"]) == spec["cases"]
                and all(row[k] == v for k, v in spec.items() if k != "cases"),
                "sites plan",
            )
        else:
            require(row["plan"] == spec, "plan mismatch " + name)
        if name in ("sites", "streams"):
            contract_plan(dest, name, binaries)
        elif name in ("mux", "drain"):
            require(spec["sha256"] == binaries["X"], "wrong candidate")
        elif name == "rehearsal":
            for k, role in (("origin", "fault"), ("kubio", "X")):
                require(spec["files"][k]["sha256"] == binaries[role], "rehearsal input")
        elif name == "ops":
            require(spec["hashes"]["rust-origin"] == binaries["origin"], "ops origin")
        args = (
            ["--audit", file]
            if name in ("mux", "drain", "sites", "streams")
            else ["--output", file, "--check"]
        )
        subprocess.run(
            [sys.executable, "-B", f"tests/{script}.py", *args],
            env={**env(), "KUBIO": "unused-offline"},
            check=True,
            stdout=subprocess.DEVNULL,
        )
    site = read(dest / "sites.json")["cases"]
    streams = read(dest / "streams.json")["cases"]
    require(len(site) == 34 and len(streams) == 12, "contract count")
    return {
        arm: {
            "spa": sum(v[arm]["pass"] for k, v in site.items() if k.startswith("spa.")),
            "multihost": sum(
                v[arm]["pass"] for k, v in site.items() if not k.startswith("spa.")
            ),
            "streams": sum(v[arm] for v in streams.values()),
        }
        for arm in "BCX"
    }


def audit(dest):
    first, l1 = verify_run(dest, "L1")
    binaries, compat = verify_run(dest, "compat")
    require(first.items() <= binaries.items(), "suite binary drift")
    config = read(dest / "config.log")
    require(config["valid"] == 13 and config["rejected"] == 52, "config count")
    for name in ("cargo-X", "cargo-lean"):
        log = (dest / f"{name}.log").read_text()
        require(
            log.count("test result: ok.") == 2
            and "http_with_real_backend ... ok" in log,
            name,
        )
    origin = (dest / "cargo-origin.log").read_text()
    require(
        "test loopback_contract ... ok" in origin
        and origin.count("test result: ok.") == 2,
        "origin loopback",
    )
    for name in CHALLENGES:
        require(f"ACME {name} OK:" in (dest / f"{name}.log").read_text(), name)
    return {
        "binaries": binaries,
        "seconds": {"L1": l1, "compat": compat},
        "contracts": evidence(dest, binaries),
        "origin": "loopback_contract",
        "acme": list(CHALLENGES),
        "recovery": read(dest / "rehearsal.json")["summary"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("level", choices=[*LIMITS, "audit"])
    parser.add_argument("out", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    require(__debug__, "Python assertions must be enabled")
    if args.level == "audit":
        require(not args.dry_run, "audit is offline")
        print(json.dumps(audit(args.out), indent=2))
    else:
        with exclusive():
            run(args.level, args.out.resolve(), args.dry_run)
