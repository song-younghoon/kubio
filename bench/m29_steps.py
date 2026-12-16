"""Drive the two-terminal example with installed dist/m29 tools. No raw logs."""

import json
import os
import select
import shutil
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path

from m26_model import sha

if not __debug__:
    sys.exit("run without -O")
B = Path("dist/m29").resolve()
k = B / "kubio"
c = B / "kubio-migrate"
demo = [sys.executable, "-B", "-u", "examples/m29/demo.py"]


def cmd(*args, rc=0):
    p = sp.run(args, capture_output=True, check=False, timeout=3)
    assert p.returncode == rc
    return p.stdout.decode().strip()


def wait_for_prompt(peer):
    data = b""
    while not data.endswith(b"quit > "):
        assert select.select([peer.stdout], [], [], 3)[0]
        b = os.read(peer.stdout.fileno(), 3000)
        assert b
        data += b
    return data.count(b"#")


def main():
    plan = {
        "budget_s": 15,
        "prep_s": 3,
        "steps_s": 6,
        "cleanup_s": 2,
        "cli": sha(c),
        "X": sha(k),
        "steps": ["v1", "v2", "rejected", "restore"],
        "generation": [1, 2, 2, 3],
        "samples": [4, 4, 2, 2],
    }
    dest = Path(sys.argv[1])
    if "--dry-run" in sys.argv:
        with (dest / "plan.json").open("x") as f:
            json.dump(plan, f, indent=2)
        sys.exit()
    assert plan == json.loads((dest / "plan.json").read_text())

    os.umask(0o077)
    audit = []
    with tempfile.TemporaryDirectory() as tmp:
        site = Path(tmp) / "manual"
        http = cmd(*demo, "--prepare", site)
        cfg = site / "site.toml"
        with sp.Popen(
            [*demo, "--peers", site], stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.DEVNULL
        ) as peer:
            try:
                assert not wait_for_prompt(peer)
                snapshots = {}
                for v in ("v1", "v2", "v3"):
                    src = site / (v + ".Caddyfile")
                    path = site / (v + ".toml")
                    args = (src, "--auth-input", "session", "--http-listen", http)
                    cmd(c, "inspect", *args)
                    cmd(
                        c,
                        "convert",
                        *args,
                        "--kubio",
                        k,
                        "--out",
                        path,
                        "--report",
                        site / (v + ".json"),
                    )
                    snapshots[v] = sha(path)
                    cmd(k, "check", "-c", path)
                shutil.copy(site / "v1.toml", cfg)
                with sp.Popen(
                    [k, "run", "-c", cfg], stdout=sp.DEVNULL, stderr=sp.DEVNULL
                ) as proc:
                    try:
                        deadline = time.monotonic() + 3
                        while not (site / ".kubio/site.toml.sock").is_socket():
                            assert time.monotonic() < deadline and proc.poll() is None
                            time.sleep(0.01)
                        for i, v in enumerate(("v1", "v2", "v3", "v1")):
                            if i:
                                (site / (v + ".toml")).replace(cfg)
                            assert sha(cfg) == snapshots[v]
                            if i:
                                cmd(k, "reload", "-c", cfg, rc=int(i == 2))
                            status = json.loads(cmd(k, "status", "-c", cfg))
                            assert status["generation"] == plan["generation"][i]
                            peer.stdin.write((plan["steps"][i] + "\n").encode())
                            peer.stdin.flush()
                            count = wait_for_prompt(peer)
                            assert count == plan["samples"][i]
                            audit.append(
                                {
                                    "step": plan["steps"][i],
                                    "samples": count,
                                    "generation": status["generation"],
                                    "toml": sha(cfg),
                                    "failures": status["reload_failure_total"],
                                }
                            )
                        cmd(k, "stop", "-c", cfg)
                        assert proc.wait(timeout=5) == 0
                    finally:
                        if proc.poll() is None:
                            proc.terminate()
                peer.stdin.write(b"quit\n")
                peer.stdin.flush()
                assert peer.wait(3) == 0
            finally:
                if peer.poll() is None:
                    peer.terminate()
    with (dest / "observed.json").open("x") as f:
        json.dump(audit, f, indent=2)


if __name__ == "__main__":
    main()
