"""Offline audit of the final package, case ledgers, failures and trial time."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
R = ROOT / "bench/results/m23"
PRIOR = ROOT / "bench/results/m22_5"
STAGES = ("contracts", "variants", "negative")
BASE = "c0d61fb1491a01de53dab57d132568f612535583"


def require(condition, label):
    if not condition:
        raise ValueError(label)


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(script, *args):
    return subprocess.check_output(
        [sys.executable, "-B", ROOT / script, *args], cwd=ROOT
    )


def audit_release():
    run("scripts/migrate_rules.py")
    with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as folder:
        cli = Path(folder) / "kubio-migrate"
        run("scripts/build_migrate.py", "--out", cli)
        sha = digest(cli)
        for name, status in (("Caddyfile", 0), ("Caddyfile.blocked", 2)):
            proc = subprocess.run(
                [cli, "inspect", ROOT / "examples/m23" / name, "--format", "json"],
                capture_output=True,
                check=False,
            )
            require(proc.returncode == status and not proc.stderr, name)
            require(proc.stdout == (R / (name + ".json")).read_bytes(), "report drift")
    return sha


def accounting():
    def elapsed(path):
        value = Decimal(path.read_text().strip())
        require(value.is_finite() and value >= 0, "elapsed time")
        return value

    def seconds(folder, phase):
        return elapsed(folder / (phase + ".dry.time")) + elapsed(
            folder / (phase + ".time")
        )

    # Before the routing review the three commands were timed individually.
    # Charge 2s more for copying/removing that small fixture and ad hoc checks.
    times = {name: seconds(R / "preflight", name) for name in STAGES}
    final = {name: seconds(R, name) for name in (*STAGES, "smoke")}
    require(min(*times.values(), *final.values()) > 0, "empty trial")
    wall = elapsed(R / "final.time")
    overhead = wall - sum(final.values())
    require(overhead >= Decimal("-0.05"), "missing setup")
    # Charge setup and cleanup conservatively to every per-stage limit.
    margin = max(0, overhead) + 2
    require(final["smoke"] + margin <= 30, "L1")
    require(final["contracts"] + times["contracts"] + margin <= 150, "contracts")
    require(
        sum(final[k] + times[k] for k in ("variants", "negative")) + margin <= 150,
        "auxiliary",
    )
    total = sum(times.values()) + wall + 2
    require(total <= 330, "time budget")
    log = (R / "smoke.log").read_text()
    for count in (29, 1):
        require(log.count(f"ok. {count} passed; 0 failed;") == 2, "Rust builds")
    require("CLI ready, check passed, P16 blocked" in log, "smoke")
    return {
        "preflight": float(sum(times.values())),
        "final_wall": float(wall),
        "allowance": 2,
        "charged": float(total),
    }


def main():
    require(__debug__, "must run with assertions")
    cli = audit_release()
    baseline = read(PRIOR / "checks-summary.json")
    refs = {k: baseline["binaries"][k] for k in "CX"} | {"cli": cli}
    counts = {"spa": 20, "multihost": 14, "streams": 12}
    for role in "CX":
        require(baseline["contracts"][role] == counts, "baseline coverage")
    for name in STAGES:
        plan = read(R / (name + ".plan.json"))
        if name == "negative":
            require(plan["plan"]["sha256"] == {"cli": cli, "X": refs["X"]}, name)
        else:
            require(
                plan["sha256"] == refs and plan["variants"] == (name == "variants"),
                name,
            )
            require(plan["baseline"] == dict.fromkeys("CX", counts), "baseline")
            require(sum(plan["estimate_s"].values()) <= plan["cap_s"], "dry run")
        script = (
            "bench/m23_negative.py" if name == "negative" else "tests/m23_contracts.py"
        )
        run(script, "--audit", R / (name + ".json"))
    negative = read(R / "negative.json")
    negative_counts = {
        k: len(negative[k]) for k in ("blocked", "io_failures", "positive")
    }
    require(
        min(negative_counts["blocked"], len(read(R / "variants.json")["results"]))
        >= 12,
        "coverage",
    )
    variants = read(R / "variants.json")["summary"]
    require(all(row["passed"] == 1 for row in variants.values()), "variant")
    raw = read(R / "contracts.json")["results"]
    blocked = raw["original"]["cases"]
    streams = raw["streams"]["cases"]
    separate = raw["sites-minus-health-timeout"]["cases"]
    ledger = {}
    for case, response in (blocked | streams).items():
        group = (
            "streams"
            if case in streams
            else "spa"
            if case.startswith("spa.")
            else "multihost"
        )
        require(
            response["status"] == ("passed" if group == "streams" else "blocked"),
            "case",
        )
        ledger[case] = {
            "service": group,
            "automatic": "mapping_required" if group == "streams" else "unsupported",
            "after_mapping": response["status"],
            "cause": "L17" if group == "streams" else "P16",
        }
    require(
        set(ledger) == set(read(ROOT / "docs/m22-matrix.json")["case_outcomes"]),
        "case IDs",
    )
    require(
        set(separate) == set(blocked)
        and all(r["status"] == "passed" for r in separate.values()),
        "diagnostic",
    )
    for group, expected in counts.items():
        require(sum(r["service"] == group for r in ledger.values()) == expected, group)
    for name in ("v1", "v2"):
        require(
            raw["streams"]["data"]["generations"][name]["auto"]["status"]
            == "mapping_required",
            name,
        )
    decisions = {
        "schema": "kubio.m23.decision.v1",
        "base": BASE,
        "sha256": refs,
        "baseline": counts,
        "originals": {"passed_after_mapping": len(streams), "blocked": len(blocked)},
        "diagnostic_only": {"sites-minus-health-timeout": len(separate)},
        "variants": len(variants),
        "safety": negative_counts,
        "cases": ledger,
        "seconds": accounting(),
        "all_46_migrated": False,
        "added_rule_blocked": True,
        "production_cutover": False,
    }
    print(json.dumps(decisions, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
