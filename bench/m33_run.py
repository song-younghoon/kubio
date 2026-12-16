"""Bounded local lifecycle trials. Every attempt has its own directory and clock."""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from m32_run import run, sha, write

ROOT = Path(__file__).resolve().parents[1]
PHASES = {
    "manual": ("examples/m33/demo.py", 38),
    "monitor": ("examples/m33/monitor/trial.py", 28),
    "orders": ("tests/m32_orders.py", 55),
    "pressure": ("tests/m33_pressure.py", 45),
    "auto": ("tests/m33_auto.py", 80),
    "admin": ("tests/m31_admin.py", 10),
    "regression": (None, 60),
}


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
