"""Exercise the documented one-command demo on the lean release in the manual budget."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from m32_run import sha, write

DEMO = "examples/m34/demo.py"


def audit(path, binary):
    spec = json.loads(path.with_suffix(".plan.json").read_text())
    lines = json.loads(path.read_text())["stdout"].splitlines()
    assert spec["demo"] == sha(Path(DEMO)) and spec["kubio"] == binary
    assert lines[0].startswith("현재 두 사이트 정상")
    for n, expected in enumerate(
        (
            "normal -> warning via clock",
            "warning -> critical via clock",
            "critical -> normal via manual_reload",
        ),
        1,
    ):
        assert (
            lines[n + 1].startswith(f"#{n} ")
            and "alpha.test" in lines[n + 1]
            and expected in lines[n + 1]
        )
    assert re.search(r"로그 누락 [1-9]\d*건", lines[-3])
    assert "259건" in lines[-2] and "재시작" in lines[-1]
    return "normal now, earlier critical, global loss and restart reported"


def main():
    start = time.monotonic()
    folder = Path(sys.argv[1])
    spent = {
        p.parent.name: json.loads(p.read_text())["elapsed_s"]
        for p in folder.glob("*/time.json")
    }
    limit = min(20, 325 - sum(spent.values()), 50 - spent["manual"])
    if not __debug__ or limit < 15:
        raise ValueError("manual time exhausted or assertions disabled")
    here = folder / "lean"
    here.mkdir()
    binary = os.environ["KUBIO_LEAN"]
    cmd = [sys.executable, "-B", DEMO, "--kubio", binary]
    timing = {
        "limit_s": limit,
        "phase": "lean",
        "kubio": sha(binary),
        "completed": [],
        "ok": False,
    }
    path = here / "lean.json"
    deadline = start + limit - 2
    try:
        proposal = json.loads(subprocess.check_output([*cmd, "--dry-run"], timeout=2))
        write(
            path.with_suffix(".plan.json"),
            {
                "exec": cmd,
                "demo": sha(Path(DEMO)),
                "kubio": sha(binary),
                "cap_s": limit,
                "expected": "healthy now, critical then manual clear, overflow 259 and restart",
                "fixture": proposal,
            },
        )
        timing["completed"].append("dry-run")
        proc = subprocess.run(
            ["timeout", "-k", "1s", f"{deadline - time.monotonic():.3f}s", *cmd],
            capture_output=True,
            text=True,
            check=True,
        )
        write(path, {"stdout": proc.stdout})
        print(audit(path, sha(binary)))
        timing["completed"].append("lean")
        timing["ok"] = True
    finally:
        timing["elapsed_s"] = round(time.monotonic() - start, 3)
        write(here / "time.json", timing)
        print(timing)


if __name__ == "__main__":
    main()
