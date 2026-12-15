"""Recompute both M22 decisions offline, with no product, Caddy or network startup."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from experiment import digest
from m8_report import require
from m21_perf import plan as previous_plan
from m21_perf_report import report as previous_report
from m22_checks import CASES
from m22_detail import check as detailed
from m22_plot import render
from m22_report import report

ROOT = Path(__file__).resolve().parents[1]
R = ROOT / "bench/results/m22"


def read(name):
    return json.loads((R / name).read_bytes())


def command(script, *args):
    return subprocess.check_output(
        [sys.executable, "-B", script, *args],
        cwd=ROOT,
        env={
            **os.environ,
            "PYTHONPATH": str(ROOT / "bench"),
            "KUBIO": str(ROOT / "dist/m22/kubio-X"),
        },
    )


def verify_source(name, expected):
    path = ROOT / "bench" / name
    if name == "main.go":
        path = ROOT / "bench/m10load/main.go"
    if name in ("main.rs", "Cargo.lock", "Cargo.toml"):
        path = ROOT / "bench/rust-origin" / ("src" if name == "main.rs" else "") / name
    original = R / "executed" / (name + ".txt")
    require(
        digest(original if original.exists() else path) == expected,
        "input hash: " + name,
    )


def checks(arms):
    seconds = {
        "L1": 1
        + sum(
            float((R / (n + ".time")).read_text())
            for n in ("smoke", "sitesSmoke", "streamSmoke")
        ),
        "compat": 0,
    }
    for name in CASES:
        dry = read(name + ".dry")
        record = read(name + ".elapsed")
        require(
            record["level"] == dry["level"]
            and record["returncodes"] == [0] * len(dry["commands"])
            and 0 < record["elapsed_s"] <= dry["cap"] <= dry["remaining"],
            "test exit/time " + name,
        )
        seconds[record["level"]] += record["elapsed_s"]
        for label, sha in dry["hashes"].items():
            item = Path(label)
            if item.is_absolute():
                require(
                    sha in (R / "build/x-final.log").read_text(),
                    "unverified test binary",
                )
                if item.name == "kubio-X":
                    require(sha == arms["X"], "regression not on X")
            else:
                require(digest(ROOT / item) == sha, "changed check " + label)
    require(
        (R / "cargo.log").read_text().count("test result: ok.") == 4,
        "missing Rust matrix",
    )
    require(
        read("config.log")["rejected"] == 52 and read("config.log")["valid"] == 13,
        "config boundaries",
    )
    for name in ("mux", "drain"):
        require(read(name + ".plan.json")["sha256"] == arms["X"], "wrong mux build")
        command(f"tests/m21_{name}.py", "--audit", R / (name + ".json"))
    for name in ("ops", "edges", "rehearsal"):
        command(f"tests/m21_{name}.py", "--output", R / (name + ".json"), "--check")
    require(
        read("rehearsal.plan.json")["files"]["kubio"]["sha256"] == arms["X"],
        "wrong recovery build",
    )
    command("tests/m21_rehearsal_test.py", R / "rehearsal.json")
    for tag in ("sites", "sitesSmoke", "streams", "streamSmoke"):
        spec = read(tag + ".plan.json")
        require(
            spec["sha256"]
            == {a: arms[a] for a in ("BC" if tag.endswith("Smoke") else "BCX")},
            "wrong site binary",
        )
        if tag.startswith("sites"):
            raw = read(tag + ".json")
            require(
                list(raw["cases"]) == spec["cases"]
                and all(raw[k] == v for k, v in spec.items() if k != "cases"),
                "site plan drift",
            )
            for name, sha in spec["source_sha256"].items():
                require(digest(ROOT / name) == sha, "site input " + name)
            command("tests/m22_sites.py", "--audit", R / (tag + ".json"))
        else:
            for name, sha in spec["sources"].items():
                base = "tests" if name.endswith(".py") else "examples/m22/streams"
                require(digest(ROOT / base / name) == sha, "stream input " + name)
            command("tests/m22_streams.py", "--audit", R / (tag + ".json"))
    command("tests/m22_sites_test.py", R / "sites.json")
    command("tests/m22_stream_audit.py", R / "streams.json")
    command("bench/m22_matrix.py", "--check")
    for stage in ("split", "final", "detail"):
        seconds[stage] = float((R / (stage + ".time")).read_text())
        require(
            read(stage + ".json")["elapsed_s"] <= seconds[stage] + 0.01,
            "elapsed " + stage,
        )
    seconds["final"] += seconds.pop("detail")
    require(
        seconds["L1"] <= 30
        and seconds["compat"] <= 70
        and seconds["split"] <= 110
        and seconds["final"] <= 120,
        "stage budget",
    )
    seconds["total"] = sum(seconds.values())
    return seconds


def verify(release):
    require(__debug__, "run without -O")
    subprocess.run(["sha256sum", "--quiet", "-c", R / "X.sha256"], cwd=ROOT, check=True)
    old = R.parent / "m21"
    prev = previous_report(old / "perf.json", previous_plan())
    require(prev == json.loads((old / "perf-summary.json").read_bytes()), "M21 main")
    latency = json.loads(
        command(
            "bench/m21_latency.py", old / "perf.json", old / "latency.json", "--audit"
        )
    )
    require(
        latency == json.loads((old / "latency-summary.json").read_bytes()),
        "M21 latency",
    )
    meta = read("final.json")["meta"]
    hashes = {a: v["sha256"] for a, v in meta["env"]["executable"].items()}
    arms = {k: hashes[k] for k in "ABX"}
    arms["C"] = hashes["caddy"]
    require(len(set(arms.values())) == 4, "mixed arms")
    for log in ("release-forced", "clean", "detail-isolated"):
        require(arms["X"] in (R / f"build/{log}.log").read_text(), "missing final SHA")
    if release:
        require(digest(release) == arms["X"], "mismatched release")
    for stage in ("smoke", "split", "final", "detail"):
        current = read(stage + ".json")["meta"]
        for k in ("boot", "layout", "certs"):
            require(current[k] == meta[k], "different " + k)
        for name, sha in current["env"]["inputs"].items():
            verify_source(name, sha)
        for k, v in current["env"]["executable"].items():
            if stage == "detail" and k in ("B", "X", "driver"):
                require(
                    hashes[k] != v["sha256"]
                    and v["sha256"] in (R / "build/detail2.log").read_text(),
                    "trace binary",
                )
            else:
                require(hashes[k] == v["sha256"], "driver or executable drift")
        require(current["templates"]["B"] == meta["templates"]["B"], "profile drift")
        observed = (
            detailed(R / "detail.json")
            if stage == "detail"
            else report(R / (stage + ".json"))
        )
        require(observed == read(stage + "-summary.json"), "changed analysis " + stage)
    require(render(R) == (R / "latency.svg").read_text(), "SVG differs")
    seconds = checks(arms)
    matrix = json.loads((ROOT / "docs/m22-matrix.json").read_bytes())
    final = read("final-summary.json")
    fixed = {}
    for arm in "BX":
        f = [
            r
            for r in final["samples"]
            if r["group"] == "main" and r["case"] == "F" and r["arm"] == arm
        ]
        fixed[arm] = {
            "pass": sum(r["slo"] for r in f),
            "scheduled": sum(r["planned"] for r in f),
            "missed": sum(r["missed"] for r in f),
            "errors": sum(r["errors"] for r in f),
            "late": sum(r["late"]["n"] for r in f),
        }
    return {
        "arms": arms,
        "seconds": seconds,
        "fixed": fixed,
        "p99_over_2x": {
            "M21": prev["main"]["F"]["p99_over_2x"],
            "M22_AB": read("split-summary.json")["groups"]["mainF"]["p99_over_2x"],
            "M22_BX": final["groups"]["mainF"]["p99_over_2x"],
        },
        "alerts": {k: v["alerts"] for k, v in final["groups"].items()},
        "features": matrix["after"],
        "contracts": matrix["passed"],
        "cases": matrix["case_count"],
        "production_switch": False,
        "independent_hosts": False,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--release", type=Path)
    print(json.dumps(verify(p.parse_args().release), ensure_ascii=False, indent=2))
