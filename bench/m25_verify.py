"""Recompute M25 from the saved loopback evidence. No server or network."""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from m24_verify import ROOT, check, load, regression, run, sha

DATA = ROOT / "bench/results/m25"
START = "f192ff0d7706dac16e0edde60a46f30a50730bd6"
BEFORE = DATA / "pre-group"
INITIAL = DATA / "initial-cli"
CLI = {"http", "negative", "contracts", "variants", "defaults"}
PRODUCT = CLI | {
    "smoke",
    "serial-x",
    "generations",
    "overlap",
    "lifecycle",
    "regression",
}
ABORTED = {"generations-plan", "overlap-initial"}


def plan(folder):
    name = folder.name.split("-")[0]
    record = load(folder / f"{name}.plan.json")
    return record.get("plan", record)


def times():
    ledger = {}
    for root, phases in [
        (DATA, PRODUCT | ABORTED | {"serial-c"}),
        (BEFORE, PRODUCT),
        (INITIAL, CLI),
    ]:
        check({p.parent.name for p in root.glob("*/elapsed")} == phases, root)
        for name in phases:
            folder = root / name
            lines = (folder / "elapsed").read_text().splitlines()
            elapsed = float(lines[-1])
            budget = folder / "budget.json"
            if budget.exists():
                spec = load(budget)
                check((folder / "status").read_text() == "passed\n", name)
            else:
                spec = plan(folder)
            estimate = spec["estimate_s"]
            if isinstance(estimate, dict):
                estimate = sum(estimate.values())
            check(
                0 < estimate <= spec["cap_s"] and 0 < elapsed <= spec["cap_s"], folder
            )
            check(
                lines[:-1]
                == (
                    ["Command exited with non-zero status 1"] if name in ABORTED else []
                ),
                folder,
            )
            ledger[str(folder.relative_to(DATA))] = elapsed
    check(len(ledger) == len(list(DATA.rglob("elapsed"))), "unaccounted phase")
    total = round(sum(ledger.values()), 2)
    check(total + 2 <= 330, "combined budget")
    return {"phase_s": ledger, "sum_s": total, "extra_allowance_s": 2, "cap_s": 330}


def replay(folder, hashes, source=ROOT):
    name = folder.name.split("-")[0]
    spec = plan(folder)
    ids = spec["sha256"]
    if name == "serial":
        ids = {spec["arm"]: ids}
    check(
        ids == {k: hashes[k] for k in ids}
        and ("X" in ids or folder.name == "serial-c"),
        folder,
    )
    script = {
        "negative": "bench/m25_negative.py",
        "variants": "tests/m25_contracts.py",
        "lifecycle": "tests/m24_lifecycle.py",
        "defaults": "tests/m24_defaults.py",
    }.get(name, f"tests/m25_{name}.py")
    return json.loads(run(source / script, "--audit", folder / f"{name}.json"))


def services():
    matrix = load(ROOT / "docs/m22-matrix.json")
    results = load(DATA / "contracts/contracts.json")["results"]
    cases = results["original"]["cases"] | results["streams"]["cases"]
    check(
        len(matrix["features"]) == 169
        and cases.keys() == matrix["case_outcomes"].keys(),
        "contract IDs",
    )
    check(
        all(v == {"C": True, "X": True, "status": "passed"} for v in cases.values()),
        "C/X",
    )
    rows = {}
    for key, prefix, n in [
        ("spa", "spa.", 20),
        ("multi", ("rules.", "pool."), 14),
        ("streams", "stream-", 12),
    ]:
        passed = sum(k.startswith(prefix) for k in cases)
        check(passed == n, key)
        rows[key] = {
            "passed": n,
            "blocked": 0,
            "failed": 0,
            "not_run": 0,
            "mapping": key == "streams",
        }
    return rows


def restore(path, folder):
    subprocess.run(
        ["git", "apply", "--no-index", "--unidiff-zero", folder / "restore.patch"],
        cwd=path,
        check=True,
    )


def previous(path, final, hashes):
    # Reconstruct two superseded test programs in a disposable tree. The
    # accepted oracles and the archives themselves remain read-only.
    old = load(BEFORE / "build.json")
    prev = old["sha256"]
    check(
        all((prev[k] != hashes[k]) == (k in ("X", "lean")) for k in prev),
        "metrics build",
    )
    sources = set(plan(INITIAL / "negative")["source_sha256"]) | {
        "src/server/admin.rs",
        "scripts/build_migrate.py",
        "bench/results/m22_5/checks-summary.json",
    }
    for file in sorted(sources):
        check(not Path(file).is_absolute() and ".." not in Path(file).parts, file)
        dest = path / file
        dest.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(ROOT / file, dest)
    (path / "tests").mkdir()
    for script in (ROOT / "tests").glob("*.py"):
        shutil.copyfile(script, path / "tests" / script.name)
    assets = Path("examples/m22/sites/public")
    shutil.copytree(ROOT / assets, path / assets)
    restore(path, BEFORE)
    for file, digest in old["source_sha256"].items():
        check(
            sha((path if file == "src/server/admin.rs" else ROOT) / file) == digest,
            file,
        )
    regression(BEFORE, prev, 37)
    for name in sorted(PRODUCT - {"smoke", "regression"}):
        replay(BEFORE / name, prev, path if name == "generations" else ROOT)
    restore(path, INITIAL)
    cli = path / "initial"
    run(path / "scripts/build_migrate.py", "--out", cli)
    check(sha(cli) == old["initial_cli_sha256"], "early CLI")
    for name in sorted(CLI):
        row = replay(
            INITIAL / name,
            prev | {"cli": sha(cli)},
            path if name in ("negative", "http") else ROOT,
        )
        if name in ("http", "negative", "variants", "contracts"):
            check(row == final[name], name)
    for name in sorted(ABORTED):
        folder = DATA / name
        restore(path, folder)
        spec = plan(folder)
        for f, digest in spec["sources"].items():
            check(sha(path / "tests" / f) == digest, f)
        check(spec["sha256"]["X"] == prev["X"], name)
    folder = DATA / "overlap-initial"
    raw = load(folder / "overlap.json")
    check(raw["plan_sha256"] == sha(folder / "overlap.plan.json"), "aborted trial")
    short = [
        (arm, c["end_us"] - c["start_us"])
        for arm, row in raw["runs"].items()
        for c in row["clients"]
        if c["label"].startswith("held")
        and c["target"] == "A"
        and c["end_us"] - c["start_us"] < 800000
    ]
    check(len(short) == 3 and all(a.startswith("C") for a, _ in short), "early release")
    return {"under_800ms_us": short, "generations_plan_only": True}


def examples(tmp, build):
    run("scripts/migrate_rules.py")
    cli = tmp / "kubio-migrate"
    run("scripts/build_migrate.py", "--out", cli)
    check(sha(cli) == build["sha256"]["cli"], "zipapp")
    base = ROOT / "examples/m25"
    checks = load(DATA / "example/checks.json")
    check(sha(base / "kubio.toml") == checks["manual_toml_sha256"], "native example")
    for name, report, rc in [
        ("Caddyfile", "report", 0),
        ("Caddyfile.blocked", "blocked", 2),
    ]:
        file = base / name
        check(
            sha(file) == checks[name]["input_sha256"]
            and checks[name]["published"] == (rc == 0),
            name,
        )
        p = subprocess.run(
            [cli, "inspect", file, "--format", "json"], check=False, capture_output=True
        )
        expected = load(DATA / f"example/{report}.json")
        if not rc:
            check(expected.pop("validation") == "passed", report)
        actual = json.loads(p.stdout)
        if not rc:
            actual.pop("validation")
        check(p.returncode == rc and actual == expected, report)


def receipts(result):
    """Associate user IDs with real origin receipts, separately from proxy state."""
    totals = {}
    for arm in ("serial-c", "serial-x"):
        cases = load(DATA / arm / "serial.json")["cases"]
        totals[arm] = {
            "requests": sum(len(v["clients"]) for v in cases.values()),
            "received": sum(
                bool(r["id"]) for v in cases.values() for r in v["origins"]
            ),
        }
    for key, row in load(DATA / "overlap/overlap.json")["runs"].items():
        probes = [p for p in row["origins"] if not p["id"] and p["target"] == "A"]
        inversions = sum(
            p["completion_us"] > q["completion_us"]
            for i, p in enumerate(probes)
            for q in probes[i + 1 :]
        )
        times = []
        for i, stats in enumerate(result["overlap"][key]["cycles"], 1):
            phase = f"back{i}"
            start = row["phases"][phase]["us"]
            for suffix in ["-first", ""]:
                label = phase + suffix
                users = [c for c in row["clients"] if c["label"] == label]
                seen = []
                for c in users:
                    calls = [r for r in row["origins"] if r["id"] == c["id"]]
                    check(
                        len(calls) == 1
                        and calls[0]["target"] == c["target"]
                        and c["start_us"] <= calls[0]["rx_us"] <= c["end_us"]
                        and calls[0]["status"] == c["status"] == 200,
                        label,
                    )
                    if c["target"] == "A":
                        seen.append(calls[0]["rx_us"])
                if suffix:
                    times.append((min(seen) - start) / 1000 if seen else None)
                else:
                    check(set(stats["users"][label]) == {"A", "B"}, label)
        totals[key] = {
            "A_probes": len(probes),
            "inverted_pairs": inversions,
            "first_batch_A_rx_ms": times,
        }
    return totals


def main():
    build = load(DATA / "build.json")
    check(
        build["baseline"] == START and build["clean"] and not build["pgo"], "baseline"
    )
    check(
        build["version"]["C"].startswith("v2.11.9 ")
        and all(v.startswith("1.100.1 ") for v in build["rustc_elf"].values()),
        "versions",
    )
    for file, digest in build["source_sha256"].items():
        check(sha(ROOT / file) == digest, file)
    hashes = build["sha256"]
    regression(DATA, hashes, 37)
    result = {"times": times(), "services": services()}
    for name in sorted((PRODUCT | {"serial-c"}) - {"smoke", "regression"}):
        result[name] = replay(DATA / name, hashes)
    with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
        examples(Path(tmp), build)
        result["aborted"] = previous(Path(tmp), result, hashes)
    result["receipts"] = receipts(result)
    c, x = result["serial-c"], result["serial-x"]
    check(len(x) == 11 and x.keys() == c.keys(), "serial cases")
    different = []
    for name, row in x.items():
        check(
            row["observed"] == row["expected_X"] == c[name]["expected_X"]
            and row["script"] == c[name]["script"],
            name,
        )
        if row["observed"] != c[name]["observed"]:
            different.append(name)
    check(
        set(different) == {"fails2", "passes2", "fails3", "passes3", "both", "alone"},
        "threshold divergence",
    )
    check(
        len(result["variants"]) == 14
        and all(v["passed"] == 1 for v in result["variants"].values()),
        "variants",
    )
    check(
        result["negative"]["blocked"] == 67 and result["http"]["automatic"] == 33,
        "policies",
    )
    result["verdict"] = {
        "server": "adopt_consecutive",
        "cli_thresholds": "omitted_or_one",
        "cli_http": "bounded_static",
        "serial_divergence": sorted(different),
        "production": "deferred_independent_host",
    }
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
