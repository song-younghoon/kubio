"""Bounded local lifecycle trials. Every attempt has its own directory and clock."""

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PHASES = {
    "manual": ("examples/m32/demo.py", 35),
    "orders": ("tests/m32_orders.py", 55),
    "auto": ("tests/m32_auto.py", 76),
    "admin": ("tests/m31_admin.py", 10),
    "regression": (None, 60),
}


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def write(path, data):
    with path.open("x") as f:
        print(json.dumps(data, indent=2, sort_keys=True), file=f)


def run(args, env, deadline):
    proc = subprocess.Popen(
        args,
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        _, err = proc.communicate(timeout=max(0.01, deadline - time.monotonic()))
    except BaseException:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
                proc.wait(1)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                pass
        raise
    if proc.returncode:
        # Do not persist exception messages or raw service/client output.
        frames = re.findall(rb'File "[^"]*/([a-zA-Z0-9_]+\.py)", line (\d+)', err)
        stack = [(x.decode(), int(n)) for x, n in frames[-10:]]
        raise RuntimeError(f"exit {proc.returncode} {stack}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("phase", choices=PHASES)
    p.add_argument("folder", type=Path)
    p.add_argument("--attempt", type=int, default=1)
    args = p.parse_args()
    start = time.monotonic()
    root = args.folder.resolve(strict=True)
    name = args.phase
    script, cap = PHASES[name]
    spent = sum(json.loads(f.read_text())["elapsed_s"] for f in root.rglob("time.json"))
    limit = min(325 - spent, cap + 2)
    if limit < 5 or not __debug__:
        raise ValueError("insufficient time or disabled assertions")
    here = root / (name if args.attempt == 1 else f"{name}-{args.attempt}")
    here.mkdir()
    env = dict(os.environ)
    env.pop("SSLKEYLOGFILE", None)
    env.pop("PYTHONOPTIMIZE", None)
    env.update(PYTHONPATH=str(ROOT / "bench"), PYTHONDONTWRITEBYTECODE="1")
    exe = Path(env["KUBIO"]).resolve(strict=True)
    prefix = [sys.executable, "-B"]
    deadline = start + limit
    evidence = {
        "phase": name,
        "limit_s": limit,
        "kubio": sha(exe),
        "completed": [],
        "ok": False,
    }
    try:
        if script:
            prompt = [
                *prefix,
                script,
                "--kubio",
                str(exe),
                "--output",
                str(here / f"{name}.json"),
            ]
            run([*prompt, "--dry-run"], env, deadline)
            evidence["completed"].append("dry-run")
            run(prompt, env, deadline)
            evidence["completed"].append(name)
        else:
            work = Path(env["KUBIO_WORK"])
            trials = {
                "integration": [
                    "cargo",
                    "test",
                    "--locked",
                    "--offline",
                    "--workspace",
                    "--test",
                    "integration",
                    "--target-dir",
                    str(work / "new"),
                ],
                "lean-integration": [
                    "cargo",
                    "test",
                    "--locked",
                    "--offline",
                    "--workspace",
                    "--no-default-features",
                    "--test",
                    "integration",
                    "--target-dir",
                    str(work / "lean"),
                ],
                "tls": [*prefix, "tests/tls.py", "--h2"],
                "quic": [*prefix, "tests/http3.py"],
                "reload": [*prefix, "tests/reload.py"],
                "proxy": [*prefix, "tests/proxy.py"],
                "grpc": [*prefix, "tests/proxy_grpc.py"],
                "go": [str(work / "load.test")],
                "go10": [str(work / "m10.test")],
            }
            write(
                here / "regression.plan.json",
                {
                    "cap_s": cap,
                    "estimated_s": {"prepare": 2, "cases": 43, "cleanup": 3},
                    "expect": "zero exit with native assertions enabled",
                    "commands": trials,
                },
            )
            evidence["completed"].append("dry-run")
            for label, trial in trials.items():
                run(trial, env, deadline)
                evidence["completed"].append(label)
        evidence["ok"] = True
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        evidence["error"] = str(e) if isinstance(e, RuntimeError) else "timeout"
    finally:
        evidence["elapsed_s"] = round(time.monotonic() - start, 3)
        write(here / "time.json", evidence)
        print(json.dumps(evidence))
    sys.exit(not evidence["ok"])


if __name__ == "__main__":
    main()
