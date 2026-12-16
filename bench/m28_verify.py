"""Recompute M28 decisions offline, joining client, gateway and origin observations."""

import copy
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import m26_verify
import m27_verify
from m24_verify import regression, run
from m26_model import ROOT, load, require, sha

sys.path.insert(0, str(ROOT / "tests"))
from m28_receipts import replay

DATA = ROOT / "bench/results/m28"
PLAN = load(DATA / "plan.json")
BUILD = load(DATA / "build.json")
H = BUILD["sha256"]


def inputs():
    require(
        BUILD["base"] == PLAN["base"] == "455582fa977da5d92e7d1d367dab71e103352e8a",
        "baseline",
    )
    old = load(DATA.parent / "m27/build.json")["sha256"]
    require(
        old["X"] == H["M27"] and old["cli"] == H["M27_cli"] and old["C"] == H["C"],
        "installed reference",
    )
    require(H["X"] != H["first"] and H["X"] != H["lean"], "binary separation")
    for path, digest in BUILD["inputs"].items():
        require(sha(ROOT / path) == digest, path)
    with tempfile.TemporaryDirectory() as tmp:
        exe = Path(tmp) / "kubio-migrate"
        run("scripts/build_migrate.py", "--out", exe)
        require(sha(exe) == H["cli"], "zipapp")


def reference():
    for folder in [
        "first-reference",
        "baseline",
        "reference",
        "sealed-baseline",
        "sealed-reference",
    ]:
        data = load(DATA / folder / "reference.json")
        for name, is_c in [("C", True), ("legacy", False)]:
            row = data[name]
            if folder.startswith("sealed-"):
                require(
                    row["outage"] == {"exit": 0, "log_secret_hits": 0},
                    "full log capture",
                )
            require(
                row["sha256"]
                == H[
                    "C"
                    if is_c
                    else ("X" if folder in ("reference", "sealed-reference") else "M27")
                ],
                "reference binary",
            )
            require(
                row["exit"] == 0
                and row["log_secret_hits"] == int(is_c and folder == "first-reference"),
                "reference capture",
            )
            require(
                row["client"]
                == [{"id": i, "status": v} for i, v in enumerate([200, 403, 502], 1)],
                "preflight status",
            )
            require(
                row["auth"]
                == [
                    {
                        "id": i,
                        "method": "GET",
                        "host": "site" if is_c else "target",
                        "query": is_c,
                        "extra": is_c,
                        "bytes": 0,
                        **dict.fromkeys(
                            [
                                "verify",
                                "forwarded_method",
                                "uri",
                                "forwarded_host",
                                "proto",
                                "peer",
                                "auth",
                                "cookie",
                            ],
                            True,
                        ),
                    }
                    for i in [1, 2]
                ],
                "gateway request",
            )
            require(
                row["origin"]
                == [
                    {
                        "id": 1,
                        "method": "POST",
                        "body": True,
                        "cookie": not is_c,
                        "auth": not is_c,
                        "user": is_c,
                        "groups": is_c,
                    }
                ],
                "legacy delivery",
            )
    return {
        "legacy_unchanged": True,
        "first_caddy_diagnostic_hits": 1,
        "final_log_hits": 0,
    }


def audit(phase, name, script, arm="X", old=None):
    file = DATA / phase / (name + ".json")
    plan = load(file.with_suffix(".plan.json"))
    plan = plan.get("plan", plan)
    expected = H | {"X": H[arm], "old": H.get(old)}
    actual = plan.get("sha256", plan.get("X"))
    if isinstance(actual, str):
        actual = {"X": actual}
    require(
        "X" in actual and all(expected[k] == v for k, v in actual.items()),
        phase + " binaries",
    )
    require(
        float((file.parent / "elapsed").read_text()) <= plan.get("cap_s", 30),
        "phase budget",
    )
    return json.loads(run(script, "--audit", file))


def history():
    regression(DATA, H, 49)
    for name in ("smoke", "regression"):
        require((DATA / name / "status").read_text() == "passed\n", name)
    scripts = (
        m27_verify.PHASES
        | m27_verify.EXTRA
        | dict.fromkeys(["variants", "contracts"], "tests/m28_contracts.py")
    )
    old = {"guards": "M26", "negative": "M24", "selection": "M25"}
    out = {
        k: audit(k, "auth" if k == "https" else k, script, old=old.get(k))
        for k, script in scripts.items()
    }
    with patch.object(m26_verify, "DATA", DATA), patch.object(m27_verify, "DATA", DATA):
        m26_verify.serial(out["serial"], load(DATA.parent / "m26/model.json"))
        out["services"] = m26_verify.services()
        m27_verify.verify_auth(out)
    prior = load(DATA.parent / "m27/decision.json")["final"]
    require(
        load(DATA / "negative/negative.json")["blocked"]
        == load(DATA.parent / "m27/negative/negative.json")["blocked"],
        "M27 negative inputs",
    )
    for key in ["services", "negative", "selection"]:
        require(out[key] == prior[key], key)
    require(
        len(out["variants"]) == 14
        and all(v["passed"] for v in out["variants"].values()),
        "variants",
    )
    require(
        out["http"]["automatic"] == 33
        and out["serial"]["steps"] == 63
        and len(out["serial"]["cases"]) == 11
        and out["serial"]["requests_per_server"] == 252,
        "P16",
    )
    require(len(out["https"]["cases"]) == 47, "Basic contracts")
    go = (DATA / "go/go.log").read_text().splitlines()
    require(
        go.count("PASS") == 3
        and sum(line.startswith("--- PASS:") for line in go) == 29
        and not any("FAIL" in line for line in go),
        "Go programs",
    )
    return {
        k: out[k]
        for k in ["services", "negative", "selection", "shared", "guards", "native"]
    } | {
        "basic": 47,
        "basic_differences": out["https"]["different"],
        "variants": 14,
        "http": 33,
        "serial": 11,
        "steps": 63,
        "go_tests": 29,
        "rust_per_build": [49, 1],
    }


def tamper():
    # Change the ledger in memory, bypassing file checksums to exercise the join itself.
    plan = load(DATA / "sessions/auth.plan.json")
    raw = load(DATA / "sessions/auth.json")
    rejected = []
    for test in [
        "missing-auth",
        "duplicate-origin",
        "wrong-number",
        "denied-dispatch",
        "identity",
        "credential",
        "generation",
    ]:
        doc = copy.deepcopy(raw)
        team = doc["runs"]["session"]["X"]
        app = next(r for r in team["app"] if r["case"] == "cookie-post")
        auth = next(r for r in team["auth"] if r["case"] == "cookie-post")
        if test == "missing-auth":
            team["auth"].remove(auth)
        if test == "duplicate-origin":
            team["app"].append(app.copy())
        if test == "wrong-number":
            auth["number"] += 1
        if test == "denied-dispatch":
            app.update(case="login", number=plan["cases"]["login"]["number"])
        if test == "identity":
            app["identities"]["X-Authenticated-User"] = [2]
        if test == "credential":
            app["cookie"] = 1
        if test == "generation":
            auth["source"] = 2
        try:
            replay(plan, doc)
        except ValueError:
            rejected.append(test)
        else:
            raise ValueError("undetected mutation: " + test)
    return rejected


def evaluate():
    inputs()
    results = {"reference": reference(), "regression": history()}
    for stage, x, f in [
        ("first", "try-https1", "try-faults1"),
        ("X", "sessions", "faults"),
    ]:
        proof = audit(x, "auth", "tests/m28_https.py", stage)
        native = audit(f, "faults", "tests/m28_faults.py", stage)
        require(
            proof["planned"] >= 30
            and len(proof["cases"]) == proof["planned"]
            and native["requests"] == 23,
            "coverage",
        )
        if stage == "first":
            results["first_candidate"] = {
                "cases": proof["planned"],
                "native": native["requests"],
            }
            continue
        require("client-aliases" in proof["different"], "asymmetric probe")
        results["paired"] = {
            "same_input": proof["planned"] - 1,
            "equal": proof["matched"],
            "expected_differences": [
                k for k in proof["different"] if k != "client-aliases"
            ],
            "extra_probe": "client-aliases",
        }
        results["sessions"] = proof
        results["faults"] = native
    results["scope"] = audit("scope", "scope", "tests/m28_scope.py")
    results["publication"] = audit(
        "publication", "guards", "bench/m28_guards.py", old="M27"
    )
    results["mutations_rejected"] = tamper()
    walk = load(DATA / "walkthrough/walkthrough.json")
    require(
        not walk["exit"]
        and not walk["log_secret_hits"]
        and all(walk[k] == H[k] for k in ["X", "cli"]),
        "walkthrough",
    )
    require(
        all(
            walk[k] == load(DATA / "walkthrough/walkthrough.plan.json")[k]
            for k in ["gateway", "business", "status"]
        ),
        "example",
    )
    elapsed = {
        p.parent.name: float(p.read_text().splitlines()[-1])
        for p in DATA.rglob("elapsed")
    }
    require(
        set(elapsed)
        == set(m27_verify.PHASES)
        | set(m27_verify.EXTRA)
        | {
            "smoke",
            "regression",
            "go",
            "baseline",
            "reference",
            "first-reference",
            "try-faults1",
            "try-https1",
            "sessions",
            "faults",
            "scope",
            "publication",
            "walkthrough",
            "try-demo1",
            "sealed-reference",
            "sealed-baseline",
        },
        "all attempts",
    )
    total = round(sum(elapsed.values()), 2)
    require(
        all(v > 0 for v in elapsed.values())
        and total + 5 <= sum(PLAN["budget_s"].values()) == 330,
        "330 s budget",
    )
    results["time"] = {
        "phase_s": elapsed,
        "elapsed_s": total,
        "allowance_s": 5,
        "budgeted_s": round(total + 5, 2),
    }
    results["decision"] = {
        "server": "adopt scoped session policy",
        "cli": "explicit --auth-input session only",
        "traffic": "hold independent host",
    }
    return results


if __name__ == "__main__":
    print(json.dumps(evaluate(), indent=2, sort_keys=True, ensure_ascii=False))
