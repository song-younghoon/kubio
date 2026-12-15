"""Offline M21 acceptance audit. No process startup except local verification commands."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from m8_report import require
from m21_perf import plan
from m21_perf_report import report

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "bench/results/m21"


def read(name):
    return json.loads((RESULTS / name).read_bytes())


def command(script, *args):
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "bench"),
        "KUBIO": os.environ.get("KUBIO", "target/release/kubio"),
    }
    return subprocess.check_output([sys.executable, "-B", script, *args], cwd=ROOT, env=env)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify(release=None):
    subprocess.run(["sha256sum", "--quiet", "-c", RESULTS / "B.sha256"], cwd=ROOT, check=True)
    s = report(RESULTS / "perf.json", plan())
    require(s == read("perf-summary.json"), "paired summary mismatch")
    a = s["executables"]["A"]["sha256"]
    b = s["executables"]["B"]["sha256"]
    require(a in (RESULTS / "build/buildA.log").read_text(), "missing pre-change build")
    require(b in (RESULTS / "build/build2.log").read_text(), "wrong final release")
    if release:
        require(digest(release) == b, "release hash mismatch")
    latency = json.loads(
        command("bench/m21_latency.py", RESULTS / "perf.json", RESULTS / "latency.json", "--audit")
    )
    require(latency == read("latency-summary.json"), "diagnosis mismatch")
    require(read("rehearsal.plan.json")["files"]["kubio"]["sha256"] == b, "rehearsal release")
    for name in ("mux", "drain"):
        command(f"tests/m21_{name}.py", "--audit", RESULTS / f"{name}.json")
    for name in ("rehearsal", "edges", "ops"):
        command(f"tests/m21_{name}.py", "--output", RESULTS / f"{name}.json", "--check")
    strict = json.loads(command("tests/m21_rehearsal_test.py", RESULTS / "rehearsal.json"))
    require(len(strict["rejected"]) >= 12, "tamper checks")
    l1 = sum(float((RESULTS / f"L1{letter}.time").read_text()) for letter in "AC")
    l2 = 0
    for name in ("L1B", "mux", "rehearsal", "regression", "edges", "drain", "ops"):
        run = read(name + ".elapsed")
        dry = read(name + ".dry")
        require(run["returncodes"] == [0] * len(dry["commands"]), "failed subprocess")
        require(
            run["level"] == dry["level"]
            and 0 < run["elapsed_s"] <= dry["cap_including_cleanup_s"] <= dry["remaining_s"],
            "run budget",
        )
        for filename, sha in dry["hashes"].items():
            require((b if Path(filename).name == "kubio-B" else digest(ROOT / filename)) == sha, filename)
        if name == "L1B":
            l1 += run["elapsed_s"]
        else:
            l2 += run["elapsed_s"]
    require(l1 <= 30 and l2 <= 150 and latency["total_s"] <= 150, "stage budget")
    require((RESULTS / "L1C.log").read_text().count("test result: ok.") == 4, "Rust matrix")
    return {
        "A": a,
        "B": b,
        "L1_s": l1,
        "fault_s": l2,
        "performance_s": latency["total_s"],
        "total_s": l1 + l2 + latency["total_s"],
        "post_reentry": strict["post_reentry"],
        "alerts": {k: v["alerts"] for k, v in s["main"].items()},
        "F_passes": [s["main"]["F"][arm]["pass_count"] for arm in ("before", "after")],
        "F_over_2x": s["main"]["F"]["p99_over_2x"],
        "diagnosis_over_2x": latency["pairs"]["p99_over_2x"],
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--release", type=Path)
    print(json.dumps(verify(p.parse_args().release), indent=2))
