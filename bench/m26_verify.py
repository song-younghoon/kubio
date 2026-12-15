"""Replay M26 evidence offline. Only the deterministic local zipapp is rebuilt."""

import json
import os
import subprocess
import tempfile
from pathlib import Path

from m24_verify import regression, run
from m26_model import ROOT, load, prior, require, sha

DATA = ROOT / "bench/results/m26"
SCRIPTS = {
    "serial": "tests/m26_serial.py",
    "overlap": "tests/m26_overlap.py",
    "generations": "tests/m26_generations.py",
    "contracts": "tests/m26_contracts.py",
    "variants": "tests/m26_contracts.py",
    "http": "tests/m25_http.py",
    "negative": "bench/m25_negative.py",
    "selection": "bench/m26_selection.py",
    "defaults": "tests/m24_defaults.py",
    "lifecycle": "tests/m24_lifecycle.py",
}


def replay(hashes):
    ledger = {}
    reports = {}
    regression(DATA, hashes, 40)
    phases = set(SCRIPTS) | {"smoke", "regression"}
    require(
        {file.parent.relative_to(DATA).as_posix() for file in DATA.rglob("elapsed")}
        == phases,
        "unaccounted phase",
    )
    for phase in sorted(phases):
        folder = DATA / phase
        elapsed = (folder / "elapsed").read_text().splitlines()
        require(len(elapsed) == 1, phase)
        ledger[phase] = float(elapsed[0])
        if phase in SCRIPTS:
            source = folder / (phase + ".json")
            spec = load(source.with_suffix(".plan.json"))
            if phase == "negative":
                spec = spec["plan"]
            expected = hashes | (
                {"old": hashes["ancient"]} if phase == "negative" else {}
            )
            ids = spec["sha256"]
            require("X" in ids and all(expected[k] == v for k, v in ids.items()), phase)
            if phase == "selection":
                require(
                    spec["source_sha256"] == sha(ROOT / SCRIPTS[phase])
                    and spec["example_sha256"]
                    == sha(ROOT / "examples/m25/Caddyfile.blocked"),
                    "selection inputs",
                )
            reports[phase] = json.loads(run(SCRIPTS[phase], "--audit", source))
        if (folder / "budget.json").exists():
            spec = load(folder / "budget.json")
            require((folder / "status").read_text() == "passed\n", phase)
        if phase != "selection":
            estimate = spec["estimate_s"]
            if isinstance(estimate, dict):
                estimate = sum(estimate.values())
            require(
                0 < estimate <= spec["cap_s"] and 0 < ledger[phase] <= spec["cap_s"],
                phase,
            )
    total = round(sum(ledger.values()), 2)
    require(total + 2 <= 330, "budget")
    reports["budget"] = {
        "cap_s": 330,
        "sum_s": total,
        "phase_s": ledger,
        "allowance_s": 2,
    }
    return reports


def services():
    matrix = load(ROOT / "docs/m22-matrix.json")
    raw = load(DATA / "contracts/contracts.json")["results"]
    original = raw["original"]
    streams = raw["streams"]
    auto = original["data"]["conversion"]
    require(
        auto["validation"] == "passed"
        and auto["X_run_sha256"]
        == auto["toml_sha256"]
        == auto["mapped"]["toml_sha256"],
        "automatic sites and --root control",
    )
    generations = streams["data"]["generations"]
    require(
        set(generations) == {"v1", "v2"}
        and all(
            g["auto"]["status"] == "mapping_required"
            and g["mapped"]["validation"] == "passed"
            for g in generations.values()
        ),
        "mapping",
    )
    cases = original["cases"] | streams["cases"]
    require(
        len(matrix["features"]) == 169
        and cases.keys() == matrix["case_outcomes"].keys()
        and all(
            row == {"C": True, "X": True, "status": "passed"} for row in cases.values()
        ),
        "case IDs",
    )
    groups = {}
    for name, prefix, n in [
        ("spa", "spa.", 20),
        ("multi", ("rules.", "pool."), 14),
        ("streams", "stream-", 12),
    ]:
        require(sum(k.startswith(prefix) for k in cases) == n, name)
        groups[name] = {
            "automatic": 0 if name == "streams" else n,
            "mapping": n if name == "streams" else 0,
            "policy": 0,
            "blocked": 0,
            "failed": 0,
            "not_run": 0,
        }
    return groups


def serial(report, baseline):
    raw = load(DATA / "serial/serial.json")["runs"]
    require(
        set(report["resolved"]) == set(baseline["different"])
        and set(report["cases"]) == set(baseline["cases"]),
        "predeclared cohort",
    )
    for name, case in baseline["cases"].items():
        for arm in "CKX":
            expected = case["K" if arm == "K" else "X"]
            run_data = raw[name][arm]
            for index, item in enumerate(expected, 1):
                snap = run_data["snapshots"][str(index)]
                require(item["up"] == snap["targets"][0][0], (arm, name, index))
                if arm != "C":
                    target = snap["probe_policies"][0]["targets"][0]
                    require(item["progress"] == target["progress"], (arm, name, index))
                    require(
                        sum(v["transition"] for v in expected[:index])
                        == snap["health_up_total"] + snap["health_down_total"],
                        "transitions",
                    )
    example = raw["example"]
    proof = example.get("original_only", example["conversion"])
    require(
        proof["input_sha256"] == sha(ROOT / "examples/m25/Caddyfile.blocked"),
        "unchanged example",
    )
    saved = load(DATA / "selection/selection.json")["example"]
    require(
        saved["output_sha256"] == proof["toml_sha256"]
        and saved["compare"] == proof["preview"],
        "packaged example",
    )


def preview(tmp, build):
    cli = tmp / "kubio-migrate"
    run("scripts/build_migrate.py", "--out", cli)
    require(sha(cli) == build["sha256"]["cli"], "zipapp")
    sample = ROOT / "examples/m25/Caddyfile.blocked"
    expected = load(DATA / "selection/selection.json")["example"]
    for mode, options, rc in [
        ("blocked", [], 2),
        ("selected", ["--probe-counting", "caddy-2.11.9"], 0),
        (
            "compare",
            ["--pool", "pool_1", "--initial", "up", "--sequence", "FFSSFSSS"],
            0,
        ),
    ]:
        cmd = [
            cli,
            "compare" if mode == "compare" else "inspect",
            sample,
            *options,
            "--format",
            "json",
        ]
        p = subprocess.run(cmd, capture_output=True, check=False, timeout=5)
        require(
            p.returncode == rc
            and not p.stderr
            and json.loads(p.stdout) == expected[mode],
            mode,
        )


def main():
    build = load(DATA / "build.json")
    baseline = load(DATA / "model.json")
    require(
        baseline == prior()
        and build["baseline"] == baseline["baseline"]
        and build["clean"]
        and not build["pgo"]
        and build["version"]["C"].startswith("v2.11.9 ")
        and all(v.startswith("1.100.1 ") for v in build["rustc_elf"].values()),
        "baseline",
    )
    hashes = build["sha256"]
    require(
        hashes["X"] == hashes["local_server"] and hashes["cli"] == hashes["local_cli"],
        "release copies",
    )
    for file, digest in build["source_sha256"].items():
        require(sha(ROOT / file) == digest, file)
    run("scripts/migrate_rules.py")
    with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
        preview(Path(tmp), build)
    result = replay(hashes)
    serial(result["serial"], baseline)
    result["services"] = services()
    require(
        result["http"]["automatic"] == 33
        and len(result["variants"]) == 14
        and all(row["passed"] == 1 for row in result["variants"].values()),
        "HTTP and variants",
    )
    original = load(ROOT / "bench/results/m25/negative/negative.json")
    require(
        load(DATA / "negative/negative.json")["blocked"] == original["blocked"],
        "default guards",
    )
    require(
        result["selection"]["selected"] == 6 and result["selection"]["blocked"] == 61,
        "explicit cohort",
    )
    result["decision"] = {
        "server": "adopt_consecutive_default_and_explicit_caddy_2_11_9",
        "cli": "opt_in_counts_only",
        "scheduling": "serial_per_target",
        "production": "hold_independent_host",
    }
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
