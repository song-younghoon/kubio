"""Recompute M24 decisions from sealed ledgers. No service, network or Rust build."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "bench/results/m24"
START = "fdafc356d9d4d50de1d50dee23e9946ac16a4e0c"
PHASES = {
    "smoke",
    "deadline",
    "lifecycle",
    "contracts",
    "variants",
    "defaults",
    "negative",
    "regression",
}
CLI_PHASES = {"variants", "contracts", "negative", "defaults"}
ABORTED = {"lifecycle-initial", "defaults-initial"}


def check(condition, field):
    if not condition:
        raise ValueError(str(field))


def load(file):
    return json.loads(file.read_bytes())


def sha(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def run(*args):
    return subprocess.check_output(
        [sys.executable, "-B", *args],
        cwd=ROOT,
        env=os.environ
        | {"PYTHONPATH": str(ROOT / "bench"), "KUBIO": "/nonexistent/m24-offline"},
    )


def times():
    ledger = {}
    for root, phases in [
        (DATA, PHASES),
        (DATA / "first", PHASES | ABORTED),
        (DATA / "pre-guard", CLI_PHASES),
        (DATA / "previous-origin", {"regression"}),
    ]:
        check({p.parent.name for p in root.glob("*/elapsed")} == phases, root)
        for name in phases:
            folder = root / name
            elapsed = (folder / "elapsed").read_text().splitlines()
            budget = load(folder / "budget.json")
            check(
                0 < budget["estimate_s"] <= budget["cap_s"]
                and 0 < float(elapsed[-1]) <= budget["cap_s"],
                folder,
            )
            if name in ABORTED:
                check(
                    "non-zero status 1" in elapsed[0]
                    and not (folder / "status").exists(),
                    name,
                )
            else:
                check(
                    len(elapsed) == 1 and (folder / "status").read_text() == "passed\n",
                    name,
                )
            ledger[str(folder.relative_to(DATA))] = float(elapsed[-1])
    total = round(sum(ledger.values()), 2)
    check(total + 2 <= 330, "combined budget")
    return {"phase_s": ledger, "sum_s": total, "extra_allowance_s": 2, "cap_s": 330}


def replay(root, name, hashes):
    base = root / name / name
    plan = load(base.with_suffix(".plan.json"))
    identities = (plan["plan"] if name == "negative" else plan)["sha256"]
    check(identities == {k: hashes[k] for k in identities} and "X" in identities, base)
    if name == "negative" and root != DATA:
        # These plans predate the port-80 guard. Check the complete shared
        # results against the final replay without substituting a new plan.
        before = load(base.with_suffix(".json"))
        after = load(DATA / "negative/negative.json")
        check(before["plan"] == plan["plan"], base)
        check(
            all(
                before[k] == after[k]
                for k in ("positive", "migrated", "old_checker", "io_failures")
            ),
            base,
        )
        check(
            before["blocked"]
            == {k: v for k, v in after["blocked"].items() if k != "host-port"},
            base,
        )
        return
    script = {
        "negative": "bench/m24_negative.py",
        "variants": "tests/m24_contracts.py",
    }.get(name, f"tests/m24_{name}.py")
    return json.loads(run(script, "--audit", base.with_suffix(".json")))


def regression(root, hashes, unit_count):
    logs = (root / "smoke/checks.log").read_text().splitlines()
    for row, n in zip(logs[:4], [unit_count, 1] * 2, strict=True):
        check(row.startswith(f"test result: ok. {n} passed; 0 failed; 0 ignored;"), row)
    check(
        logs[4:]
        == [
            n + " OK"
            for n in [
                "m22_config",
                "core",
                "docs",
                "files",
                "tls",
                "http3",
                "proxy_grpc",
            ]
        ],
        "smoke",
    )
    replay_regression(root, hashes)


def replay_regression(root, hashes):
    folder = root / "regression"
    check(
        (folder / "checks.log").read_text().splitlines() == ["proxy OK", "reload OK"],
        "proxy",
    )
    files = load(folder / "rehearsal.plan.json")["files"]
    for k in ("kubio", "origin"):
        check(files[k]["sha256"] == hashes["X" if k == "kubio" else k], k)
    for name in ("rehearsal", "edges", "mux", "drain"):
        source = f"tests/m21_{name}.py"
        raw = folder / f"{name}.json"
        if name in ("rehearsal", "edges"):
            run(source, "--output", raw, "--check")
        else:
            check(load(raw.with_suffix(".plan.json"))["sha256"] == hashes["X"], name)
            run(source, "--audit", raw)


def services():
    results = load(DATA / "contracts/contracts.json")["results"]
    cases = results["original"]["cases"] | results["streams"]["cases"]
    check(
        cases.keys() == load(ROOT / "docs/m22-matrix.json")["case_outcomes"].keys(),
        "contract IDs",
    )
    check(
        all(v == {"C": True, "X": True, "status": "passed"} for v in cases.values()),
        "C/X",
    )
    counts = {}
    for key, prefix, n in [
        ("spa", "spa.", 20),
        ("multi", ("rules.", "pool."), 14),
        ("streams", "stream-", 12),
    ]:
        passed = sum(k.startswith(prefix) for k in cases)
        check(passed == n, key)
        counts[key] = {"passed": passed, "blocked": 0, "failed": 0, "not_run": 0}
    return counts


def main():
    build = load(DATA / "build.json")
    check(
        build["start"] == START and not build["dirty"] and not build["pgo"], "baseline"
    )
    for path, digest in build["source_sha256"].items():
        check(sha(ROOT / path) == digest, path)
    first, final = (build["versions"][k]["sha256"] for k in ("first", "final"))
    check(
        all(first[k] == final[k] for k in ("old", "C"))
        and len(set(final.values())) == 6,
        "build identities",
    )
    run("scripts/migrate_rules.py")
    with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
        cli = Path(tmp) / "kubio-migrate"
        run("scripts/build_migrate.py", "--out", cli)
        check(sha(cli) == final["cli"], "zipapp")
    result = {"times": times(), "services": services()}
    replay_regression(DATA / "previous-origin", final | {"origin": first["origin"]})
    for root, hashes in [
        (DATA / "first", first),
        (DATA / "pre-guard", final | {"cli": first["cli"]}),
        (DATA, final),
    ]:
        if root.name != "pre-guard":
            regression(root, hashes, 33 if root == DATA else 31)
        for phase in sorted(
            CLI_PHASES if root.name == "pre-guard" else PHASES - {"regression", "smoke"}
        ):
            report = replay(root, phase, hashes)
            if root == DATA:
                result[phase] = report
    check(
        len(result["variants"]) == 14
        and all(row["passed"] == 1 for row in result["variants"].values()),
        "variants",
    )
    check(result["negative"]["blocked"] == 32, "blocked")
    result["verdict"] = {
        "server": "adopt",
        "cli": "bounded_http_get_2xx",
        "recovery_and_lifetime": "passed",
        "production": "deferred_independent_host",
    }
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
