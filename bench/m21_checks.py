"""Seal and account for each local M21 check, including unsuccessful attempts."""

import argparse
import hashlib
import json
import os
import signal
import subprocess
import time
from pathlib import Path

CHECKS = {
    "ops": (12, ["m21_ops"]),
    "core": (13, ["core", "docs", "files"]),
    "regression": (32, ["proxy", "reload", "tls --h2", "http3", "proxy_grpc"]),
    "mux": (15, ["m21_mux"]),
    "rehearsal": (23, ["m21_rehearsal"]),
    "drain": (15, ["m21_drain"]),
    "edges": (15, ["m21_edges"]),
}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("case", choices=CHECKS)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    path = args.output.resolve()
    cap, scripts = CHECKS[args.case]
    plan = path.with_suffix(".dry")
    record = path.with_suffix(".elapsed")
    log = path.with_suffix(".log")
    if record.exists() or log.exists() or path.exists():
        raise FileExistsError(path)
    level = "L1" if args.case == "core" else "L2"
    spent = sum(
        row["elapsed_s"]
        for file in path.parent.glob("*.elapsed")
        if (row := json.loads(file.read_bytes()))["level"] == level
    )
    if level == "L1":
        spent += float((path.parent / "L1A.time").read_text())
    left = (30 if level == "L1" else 150) - spent
    if cap > left:
        raise TimeoutError(left)
    commands = []
    for script in scripts:
        name, *flags = script.split()
        commands.append(["python3", "-B", f"tests/{name}.py", *flags])
        if name.startswith("m21_"):
            commands[-1].extend(["--output", str(path)])
    env = {**os.environ, "PYTHONPATH": "bench"}
    seal = {
        "level": level,
        "remaining_s": left,
        "cap_including_cleanup_s": cap,
        "commands": commands,
        "expected": "all exit 0 including in-script assertions; no warmup, partial evidence kept",
        "hashes": {
            str(f): hashlib.sha256(f.read_bytes()).hexdigest()
            for f in [Path(os.environ["KUBIO"]), *(Path(cmd[2]) for cmd in commands)]
        },
    }
    if args.dry_run:
        with plan.open("x") as output:
            json.dump(seal, output, indent=2)
        if len(commands) == 1:
            subprocess.run([*commands[0], "--dry-run"], env=env, check=True)
        print(level, args.case, cap, left)
        return
    if seal != json.loads(plan.read_bytes()):
        raise ValueError("plan mismatch")
    start = time.monotonic()
    status = []
    try:
        with log.open("xb") as out:
            for cmd in commands:
                proc = subprocess.Popen(
                    cmd, env=env, stderr=subprocess.STDOUT, stdout=out, start_new_session=True
                )
                try:
                    rc = proc.wait(max(0.01, cap - 1 - (time.monotonic() - start)))
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGTERM)
                    try:
                        proc.wait(0.4)
                    finally:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        proc.wait()
                    raise
                status.append(rc)
                if rc:
                    raise subprocess.CalledProcessError(rc, cmd)
    finally:
        result = {"level": level, "elapsed_s": time.monotonic() - start, "returncodes": status}
        record.write_text(json.dumps(result) + "\n")
        print(result)


if __name__ == "__main__":
    main()
