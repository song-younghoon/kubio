"""Replay archived M22.5 inputs, suites, timing and measurements without running a server."""

import argparse
import json
from decimal import Decimal
from pathlib import Path
from statistics import median

from experiment import digest
from m8_report import require
from m22_5_checks import LIMITS, audit, read
from m22_5_deps import PACKAGES, check
from m22_5_report import report

R = Path("bench/results/m22_5")
BASE = "301022dea0bb1b722b47b4a8121567cdee8a00d4"


def elapsed(root, caps):
    result = {}
    for stage, limit in caps.items():
        times = [
            Decimal((root / (stage + suffix)).read_text().strip())
            for suffix in (".time", ".dry.time")
        ]
        require(min(times) > 0 and sum(times) <= limit, stage + " wall time")
        result[stage] = sum(times)
    total = sum(result.values())
    require(total <= 330, "aggregate budget")
    return {k: float(v) for k, v in {**result, "total": total}.items()}


def costs(samples):
    result = {}
    for case, arm in sorted({(s["case"], s["arm"]) for s in samples}):
        rows = [s for s in samples if (s["case"], s["arm"]) == (case, arm)]
        fixed = case == "F"
        for row in rows:
            require(row["valid"] and row["errors"] == 0, "invalid sample")
            if fixed:
                require(
                    row["slo"]
                    and row["p99"] <= 10
                    and row["planned"] == 36000
                    and 1000 * (row["missed"] + row["errors"]) <= row["planned"],
                    "fixed load SLO",
                )
        result[case + arm] = {
            "samples": len(rows),
            "slo_pass": sum(s["slo"] for s in rows) if fixed else None,
            "errors": sum(s["errors"] for s in rows),
            "missed": sum(s["missed"] for s in rows),
            "over_10_ms": sum(s["late"]["n"] for s in rows) if fixed else None,
            "median": {
                key: median(s[key] for s in rows)
                for key in ("rps", "cpu", "p99", "pss", "fds", "new_per_10k")
            },
        }
    return result


def dependencies():
    dest = R / "deps"
    inventory = check(dest)
    audited = {}
    for phase, label in (("before", "base-src"), ("after", "candidate")):
        for name in PACKAGES:
            data = read(dest / f"audit-{label}-{name}.json")
            counts = inventory[name][phase]["counts"]
            require(
                data["lockfile"]["dependency-count"] == 1 + sum(counts.values())
                and not data["vulnerabilities"]["found"]
                and not data["warnings"]
                and not data["settings"]["ignore"],
                "audit " + name,
            )
            audited[f"{phase}-{name}"] = data["database"]["advisory-count"]
    return {
        "unique": inventory["unique"],
        "direct": {k: inventory[k]["after"]["direct"] for k in PACKAGES},
        "rustsec": audited,
    }


def verify(release):
    require(__debug__, "assertions required")
    checks = audit(R / "checks")
    require(checks == read(R / "checks-summary.json"), "checks summary")
    require(sum(checks["contracts"]["X"].values()) == 46, "contract regression")
    reports = {}
    caps = dict(LIMITS)
    for stage, cases in (("main", "HWF"), ("aux", "FH")):
        data = report(R / (stage + ".json"))
        cfg = read(R / (stage + ".dry"))
        require(
            cfg == read(R / (stage + ".plan.json"))["cfg"]
            and cfg["cases"] == cases
            and data == read(R / (stage + "-summary.json")),
            stage + " summary",
        )
        caps[stage] = cfg["budget"]
        reports[stage] = data
    bins = reports["aux"]["executables"]
    require(reports["main"]["executables"].items() <= bins.items(), "main/aux drift")
    for role, name in (("X", "X"), ("C", "caddy"), ("origin", "rust")):
        require(checks["binaries"][role] == bins[name]["sha256"], name)
    build = R / "build"
    general = read(build / "general.json")
    for group in ("product", "build_inputs"):
        for path, expected in general["inputs"][group].items():
            require(digest(Path(path)) == expected, "input " + path)
    require(BASE in (build / "before.txt").read_text().splitlines(), "base")
    for name in ("A", "R", "X", "clean-X", "pipeline"):
        sha = bins[name if len(name) == 1 else "X"]["sha256"]
        require(sha in (build / (name + ".log")).read_text().split(), name + " build")
    require(
        all(general[k] == v for k, v in bins["X"].items())
        and general["arm"] == "A"
        and not general["kubio_warnings"]
        and "--locked" in general["command"],
        "general release",
    )
    if release:
        require(digest(release) == bins["X"]["sha256"], "release mismatch")
    return {
        "base": BASE,
        "dependencies": dependencies(),
        "executables": bins,
        "contracts": checks["contracts"],
        "wall_s": elapsed(R, caps),
        "costs": {stage: costs(v["samples"]) for stage, v in reports.items()},
        "main_alerts": reports["main"]["issues"],
        "aux_p99_over_2x": {
            k: v["p99_over_2x"] for k, v in reports["aux"]["groups"]["F"].items()
        },
    }


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--release", type=Path)
    print(json.dumps(verify(cli.parse_args().release), indent=2, allow_nan=False))
