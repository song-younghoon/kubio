"""Account for attempts, including setup, tool startup, failures and cleanup."""

import argparse
import json
import os
import signal
import subprocess
import time
from pathlib import Path

from experiment import digest, exclusive
from m8_report import require

CASES = {
    "config": (3, ["m22_config"]),
    "core": (8, ["core", "docs", "files"]),
    "cargo": (9, []),
    "sites": (6, ["m22_sites"]),
    "streams": (9, ["m22_streams"]),
    "regression": (28, ["proxy", "reload", "tls --h2", "http3", "proxy_grpc"]),
    "mux": (8, ["m21_mux"]),
    "rehearsal": (13, ["m21_rehearsal"]),
    "edges": (8, ["m21_edges"]),
    "drain": (8, ["m21_drain"]),
    "ops": (5, ["m21_ops"]),
}
L1 = ("config", "core", "cargo")


def run(name, out, dry):
    directory = out.parent
    level = "L1" if name in L1 else "compat"
    left = 30 if level == "L1" else 70
    if level == "L1":
        left -= sum(
            float((directory / f"{k}.time").read_text())
            for k in ("smoke", "streamSmoke", "sitesSmoke")
        )
        left -= 1  # conservative reservation for adapt --validate (two refused local probes)
    for f in directory.glob("*.elapsed"):
        d = json.loads(f.read_bytes())
        if d["level"] == level:
            left -= d["elapsed_s"]
    cap, tests = CASES[name]
    require(cap <= left, "no remaining stage time")
    commands = []
    binaries = [Path(os.environ["KUBIO"]), Path(os.environ["KUBIO_LEAN"])]
    for test in tests:
        base, *flags = test.split()
        cmd = ["python3", "-B", f"tests/{base}.py", *flags]
        if base.startswith("m21_") or name in ("streams", "sites"):
            cmd += ["--output", str(out)]
        if name in ("streams", "sites"):
            before = Path(os.environ["KUBIO_WORK"]) / "kubio-B"
            binaries.append(before)
            b, x = ("--b", "--x") if name == "streams" else ("--before", "--kubio")
            cmd.extend([b, str(before), x, str(binaries[0])])
        commands.append(cmd)
    files = [*binaries, *(Path(c[2]) for c in commands)]
    if name == "cargo":
        commands = [
            ["cargo", "test", "--workspace", "--locked", "--offline", *features]
            for features in ([], ["--no-default-features"])
        ]
    plan = {
        "level": level,
        "remaining": left,
        "cap": cap,
        "prepare": 0.5,
        "checks": cap - 1.5,
        "warmup": 0,
        "cleanup": 1,
        "commands": commands,
        "hashes": {str(f): digest(f) for f in files},
    }
    seal = out.with_suffix(".dry")
    elapsed = out.with_suffix(".elapsed")
    log = out.with_suffix(".log")
    require(not any(f.exists() for f in (out, log, elapsed)), "fresh results required")
    env = {**os.environ, "PYTHONPATH": "bench", "PYTHONDONTWRITEBYTECODE": "1"}
    if dry:
        with seal.open("x") as f:
            json.dump(plan, f, indent=2)
        for cmd in commands:
            if "--output" in cmd:
                subprocess.run(
                    [*cmd, "--dry-run"], env=env, check=True, stdout=subprocess.DEVNULL
                )
        print(level, name, cap, round(left, 3))
        return
    require(json.loads(seal.read_bytes()) == plan, "dry-run mismatch")
    t = time.monotonic()
    codes = []
    try:
        with log.open("xb") as f:
            for cmd in commands:
                proc = subprocess.Popen(
                    cmd,
                    env=env,
                    stdout=f,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                try:
                    code = proc.wait(max(0.01, cap - 1 - (time.monotonic() - t)))
                except BaseException:
                    os.killpg(proc.pid, signal.SIGTERM)
                    try:
                        proc.wait(0.5)
                    finally:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        proc.wait()
                    raise
                codes.append(code)
                require(code == 0, "failed: " + str(log))
    finally:
        d = {"level": level, "elapsed_s": time.monotonic() - t, "returncodes": codes}
        elapsed.write_text(json.dumps(d) + "\n")
        print(name, d)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("case", choices=CASES)
    p.add_argument("out", type=Path)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    with exclusive():
        run(args.case, args.out.resolve(), args.dry_run)
