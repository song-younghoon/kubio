"""Recompute M27 from sealed plans, receipt ledgers, historical oracles and the packaged CLI."""

import json
import os
import tempfile
import tomllib
from pathlib import Path
from unittest.mock import patch

import m26_verify as prior
from m24_verify import regression, run
from m26_model import ROOT, load, require, sha

DATA = ROOT / "bench/results/m27"
M26 = ROOT / "bench/results/m26"
PLAN = load(DATA / "plan.json")
BASE = load(DATA / "build.json")
HASHES = BASE["sha256"]
PHASES = {
    "native": "tests/m27_native.py",
    "contracts": "tests/m27_contracts.py",
    "variants": "tests/m27_contracts.py",
    "http": "tests/m25_http.py",
    "serial": "tests/m26_serial.py",
    "negative": "bench/m25_negative.py",
    "selection": "bench/m26_selection.py",
}
EXTRA = {
    "https": "tests/m27_https.py",
    "guards": "bench/m27_guards.py",
    "shared": "tests/m27_shared.py",
}
TIME = {}


def timing(root, phase, spec):
    folder = root / phase
    seconds = float((folder / "elapsed").read_text())
    if phase == "selection":
        # M26's offline-only plan has no estimate. Limit is in m27_run.sh.
        require(
            0 < seconds <= 30
            and spec["example_sha256"] == sha(ROOT / "examples/m25/Caddyfile.blocked"),
            phase,
        )
        TIME[str(folder.relative_to(DATA))] = seconds
        return
    expected = spec["estimate_s"]
    if isinstance(expected, dict):
        expected = sum(expected.values())
    require(0 < seconds <= spec["cap_s"] and 0 < expected <= spec["cap_s"], phase)
    TIME[str(folder.relative_to(DATA))] = seconds


def services(root, before):
    results = {}
    ids = HASHES | ({"X": HASHES["before"]} if before else {})
    regression(root, ids, 45)
    for phase in ("smoke", "regression"):
        require((root / phase / "status").read_text() == "passed\n", phase)
        timing(root, phase, load(root / phase / "budget.json"))
    for phase, script in (PHASES if before else PHASES | EXTRA).items():
        file = root / phase / (("auth" if phase == "https" else phase) + ".json")
        spec = load(file.with_suffix(".plan.json"))
        if phase == "negative":
            spec = spec["plan"]
        old = {"negative": "M24", "selection": "M25", "guards": "M26"}.get(phase)
        expected = ids | ({"old": ids[old]} if old else {})
        require(
            "X" in spec["sha256"]
            and all(expected[k] == v for k, v in spec["sha256"].items()),
            phase,
        )
        if "source" in spec:
            require(sha(ROOT / script) == spec["source"], phase)
        if "source_sha256" in spec and isinstance(spec["source_sha256"], str):
            require(sha(ROOT / script) == spec["source_sha256"], phase)
        timing(root, phase, spec)
        results[phase] = json.loads(run(script, "--audit", file))
    # Reuse the M26 expectations unchanged with the M27 data directory.
    with patch.object(prior, "DATA", root):
        prior.serial(results["serial"], load(M26 / "model.json"))
        results["services"] = prior.services()
    old = load(M26 / "decision.json")
    require(
        load(root / "negative/negative.json")["blocked"]
        == load(M26 / "negative/negative.json")["blocked"],
        "original HTTP denials",
    )
    results["variants_passed"] = sum(v["passed"] for v in results["variants"].values())
    require(
        results["services"] == old["services"]
        and results["negative"] == old["negative"]
        and results["selection"] == old["selection"]
        and results["http"]["automatic"] == 33
        and len(results["variants"]) == results["variants_passed"] == 14
        and results["serial"]["steps"] == 63
        and results["serial"]["requests_per_server"] == 252,
        "regression cohort",
    )
    return (
        {
            key: results[key]
            for key in (
                "services",
                "native",
                "selection",
                "negative",
                "variants_passed",
            )
        }
        | {
            "http_automatic": results["http"]["automatic"],
            "serial_cases": len(results["serial"]["cases"]),
            "serial_steps": results["serial"]["steps"],
            "serial_resolved": results["serial"]["resolved"],
        }
        | {key: results[key] for key in EXTRA if key in results}
    )


def reference():
    seal = DATA / "preflight/reference.plan.json"
    plan = load(seal)
    row = load(DATA / "preflight/reference.json")
    timing(DATA, "preflight", plan)
    require(
        plan["sha256"]["C"] == HASHES["C"]
        and sha(ROOT / "tests/m27_reference.py") == plan["source"]
        and row["plan_sha256"] == sha(seal)
        and row["exit"] == row["log_secret_hits"] == row["result_secret_hits"] == 0
        and row["bcrypt"] == {"cost": 10, "variant": "2a"}
        and row["handlers"][-3:] == ["authentication", "headers", "reverse_proxy"]
        and all(
            row[key] == {"status": 401, "restricted": True, "origin": 0}
            for key in ("missing", "short")
        )
        and all(
            row[key]["status"] == 200 and row[key]["origin"] == 1
            for key in ("exact", "long", "hop")
        )
        and row["other_host"]["origin"] == 0
        and row["receipts"] == [{"count": 1, "id": True, "credential": False}] * 3,
        "preflight",
    )
    return {
        k: row[k]
        for k in (
            "bcrypt",
            "handlers",
            "missing",
            "short",
            "exact",
            "long",
            "hop",
            "other_host",
        )
    }


def inputs():
    require(
        PLAN["base"] == BASE["baseline"] == "160b7f834f735cf373f8e6b9dde88c04b8c0edc6"
        and not BASE["pgo"]
        and BASE["rust"].startswith("rustc 1.100.1 ")
        and BASE["version"]["C"].startswith("v2.11.9 ")
        and HASHES["M26"] == load(M26 / "build.json")["sha256"]["X"]
        and HASHES["X"] == HASHES["dist_server"] != HASHES["before"]
        and HASHES["cli"] == HASHES["dist_cli"],
        "release identities",
    )
    for name, digest in BASE["source"].items():
        require(sha(ROOT / name) == digest, name)
    lock = tomllib.loads((ROOT / "Cargo.lock").read_text())
    packages = {(p["name"], p["version"]): p for p in lock["package"]}
    for item in BASE["extra"]:
        pkg = packages[item["name"], item["version"]]
        require(
            pkg["source"] == item["source"]
            and pkg["checksum"] == item["checksum"]
            and item["license"]
            and not item["build_script"],
            "license/source",
        )
    for arm in ("m26", "m27"):
        audit = load(DATA / f"audit-{arm}.json")
        require(
            audit["database"]["advisory-count"] == 1651
            and not audit["warnings"]
            and not audit["vulnerabilities"]["found"]
            and audit["lockfile"]["dependency-count"] == (202 if arm == "m26" else 207),
            "audit",
        )
    run("scripts/migrate_rules.py")
    with (
        tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp,
        patch.object(prior, "DATA", DATA),
    ):
        prior.preview(Path(tmp), BASE)


def verify_auth(result):
    auth = result["https"]
    cases = auth["cases"]
    require(
        auth["planned"] == len(cases) >= PLAN["service"]["minimum_independent_cases"],
        "coverage",
    )
    require(
        set(auth["different"])
        == {
            "ascii-73-prefix-limit",
            "utf8-73-prefix-limit",
            "unknown-host",
            "reuse-h1-deleted",
            "reuse-h2-rotated",
        },
        "differences",
    )
    require(
        all(
            auth[key] == 0
            for key in (
                "secret_hits",
                "denied_dispatch",
                "credential_dispatch",
                "wrong_id",
                "duplicate_post",
                "alias_forwarded",
            )
        ),
        "auth",
    )
    for row in cases.values():
        for item in row.values():
            if item["status"] != 200:
                require(not item["receipts"] and not item["id"], "denied")
            require(len(item["id"]) <= item["receipts"] <= 1, "cardinality")
    for name in (
        "fresh-deleted",
        "fresh-rotated-old",
        "reuse-h1-deleted",
        "reuse-h2-rotated",
        "invalid-keeps-denial",
    ):
        require(cases[name]["X"]["status"] == 401, name)
    for name, number in [
        ("h2-1", 1),
        ("h2-2", 2),
        ("fresh-added", 3),
        ("fresh-rotated-new", 1),
        ("invalid-keeps-login", 1),
    ]:
        require(cases[name]["X"]["id"] == [number], name)
    raw = load(DATA / "https/auth.json")["runs"]["team"]["X"]
    v2 = raw["activations"]["2"]
    require(
        v2["status"]["generation"] == 2 and v2["status"]["retired_generations"] == 1,
        "v1 still active",
    )
    auth["after_v2_ms"] = {
        k: round((raw["clients"][k][tag] - v2["end"]) / 1e6, 3)
        for k, tag in [
            ("sse-v1-after-v2", "end"),
            ("reuse-h1-deleted", "start"),
            ("reuse-h2-rotated", "start"),
        ]
    }
    require(
        min(auth["after_v2_ms"].values()) > 0
        and raw["idle"]["generation"] == 2
        and raw["idle"]["retired_generations"] == 0,
        "v1 drain",
    )
    require(
        result["shared"]["cases"] == 5
        and result["shared"]["response_markers"] == {"C": 4, "X": 0},
        "shared",
    )
    require(
        all(
            v["secret_hits"] == 0
            for v in [result["guards"], result["shared"], result["native"]]
        ),
        "privacy",
    )


def main():
    inputs()
    report = {
        "reference": reference(),
        "before_alias": services(DATA / "before-alias", True),
        "final": services(DATA, False),
    }
    verify_auth(report["final"])
    require(
        set(TIME) == {str(p.parent.relative_to(DATA)) for p in DATA.rglob("elapsed")},
        "phase ledger",
    )
    total = round(sum(TIME.values()), 2)
    require(total + 5 <= PLAN["budget_s"]["cap"], "cumulative budget")
    report["time"] = {
        "phases": TIME,
        "elapsed_s": total,
        "allowance_s": 5,
        "limit_s": 330,
    }
    report["decision"] = {
        "server": "adopt",
        "migration": "bounded_manual_tls",
        "production": "hold_independent_host",
    }
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
