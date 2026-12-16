"""Recompute M30 from peer observations, binding the actual binary and CLI per phase."""

import gzip
import json
import tempfile
import tomllib
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import m26_verify
import m27_verify
import m28_verify
import m29_verify
from m24_verify import regression, run
from m26_model import ROOT, load, require, sha

DATA = ROOT / "bench/results/m30"
PLAN = load(DATA / "plan.json")
BUILD = load(DATA / "build.json")
H = BUILD["sha256"]


def inputs():
    require(
        BUILD["base"] == PLAN["base"] == "6d9c81fcf1dea68d1e39fd4575d2ce693c0c01cc",
        "base",
    )
    base = load(DATA.parent / "m29/build.json")
    for k in ["rust-toolchain.toml", "docs/m22-matrix.json"]:
        require(BUILD["inputs"][k] == base["inputs"][k], k)
    for k, v in {
        "C": "C",
        "M29": "X",
        "M29_cli": "cli",
        "M27": "M27",
        "M28": "M28",
    }.items():
        require(H[k] == base["sha256"][v], k)
    require(
        H["X"] == H["installed"]
        and H["cli"] == H["installed_cli"]
        and len({H[k] for k in ("X", "lean", "M29")}) == 3,
        "builds",
    )
    require(
        BUILD["rustc"].startswith("rustc 1.100.1 ")
        and BUILD["caddy"].startswith("v2.11.9 ")
        and BUILD["cli"].startswith("kubio-migrate M30 "),
        "pins",
    )
    for path, digest in BUILD["inputs"].items():
        require(sha(ROOT / path) == digest, path)
    with tempfile.TemporaryDirectory() as d:
        cli = Path(d) / "kubio-migrate"
        run("scripts/build_migrate.py", "--out", cli)
        require(sha(cli) == H["cli"], "rebuild")
    pkg = tomllib.loads((ROOT / "Cargo.lock").read_text())["package"]
    dep = load(DATA / "dependencies.json")
    require(
        any(
            p.get("checksum") == dep["checksum"]
            and p["name"] == "fastrand"
            and p["version"] == "2.5.0"
            for p in pkg
        ),
        "dependency",
    )


def history():
    regression(DATA, H, 55)
    for phase in ["smoke", "regression"]:
        require((DATA / phase / "status").read_text() == "passed\n", phase)
    scripts = (
        m27_verify.PHASES
        | m27_verify.EXTRA
        | dict.fromkeys(["contracts", "variants"], "tests/m30_contracts.py")
    )
    old = {"negative": "M24", "selection": "M25", "guards": "M26"}
    out = {
        k: m28_verify.audit(k, "auth" if k == "https" else k, s, old=old.get(k))
        for k, s in scripts.items()
    }
    with patch.object(m26_verify, "DATA", DATA), patch.object(m27_verify, "DATA", DATA):
        m26_verify.serial(out["serial"], load(DATA.parent / "m26/model.json"))
        out["services"] = m26_verify.services()
        m27_verify.verify_auth(out)
    previous = load(DATA.parent / "m28" / "decision.json")["regression"]
    for k in ("services", "negative", "selection"):
        require(out[k] == previous[k], k)
    require(
        load(DATA / "negative/negative.json")["blocked"]
        == load(DATA.parent / "m28" / "negative/negative.json")["blocked"],
        "negative inputs",
    )
    require(
        len(out["variants"]) == 14
        and all(v["passed"] for v in out["variants"].values()),
        "variants",
    )
    s = out["serial"]
    require(
        out["http"]["automatic"] == 33
        and len(s["cases"]) == 11
        and s["steps"] == 63
        and s["requests_per_server"] == 252,
        "health",
    )
    require(
        len(out["https"]["cases"]) == 47
        and out["https"]["different"] == previous["basic_differences"],
        "Basic",
    )
    go = (DATA / "go/go.log").read_text().splitlines()
    require(
        go.count("PASS") == 3
        and sum(line.startswith("--- PASS:") for line in go) == 29
        and not any("FAIL" in line for line in go),
        "Go",
    )
    return {
        k: out[k]
        for k in ("services", "negative", "selection", "guards", "native", "shared")
    } | {
        "basic": 47,
        "basic_differences": out["https"]["different"],
        "variants": 14,
        "http": 33,
        "serial": 11,
        "steps": 63,
        "go": 29,
        "rust_per_build": [55, 1],
    }


def phase(name, script, tools):
    raw = DATA / name / (name + ".json")
    plan = load(raw.with_suffix(".plan.json"))
    require(
        plan["tools"]
        == {k: {"sha256": H[v], "path": BUILD["paths"][v]} for k, v in tools.items()},
        name + " tools",
    )
    require(
        0 < float((raw.parent / "elapsed").read_text()) <= plan["cap_s"],
        name + " budget",
    )
    return json.loads(run(script, "--audit", raw))


def current():
    tools = {"kubio": "X", "cli": "cli", "caddy": "C"}
    start = phase(
        "baseline", "examples/m30/baseline.py", {"caddy": "C", "kubio": "M29"}
    )
    distribution = phase("distribution", "examples/m30/demo.py", tools)
    transport = phase("transport", "tests/m30_faults.py", tools)
    passive = phase(
        "passive",
        "tests/m30_passive.py",
        {"K": "X", "C": "C", "M29": "M29", "cli": "cli"},
    )
    published = m28_verify.audit("publication", "publication", "bench/m30_guards.py")
    require(
        distribution["differential"] == 34
        and len(transport["differential_scenarios"]) == 21,
        "contracts",
    )
    require(
        len(distribution["mutations"]) == 10
        and len(transport["mutations_detected"]) == 11,
        "mutation checks",
    )
    samples = load(DATA / "transport/transport.json")["arms"]
    ledger = json.loads(
        gzip.decompress(
            (DATA / "distribution/distribution.receipts.json.gz").read_bytes()
        )
    )
    summary = {}
    for arm in "CK":
        # Reconcile all terminal POST deliveries with unique synthetic
        # identifiers per profile. A gateway rejection is never an order.
        rejected = deliveries = 0
        for record in [row[arm] for row in ledger.values()] + [samples[arm]]:
            orders = record.get("orders", record.get("business"))
            clients = record["clients"]
            if isinstance(clients, dict):
                clients = list(clients.values())
            ids = {c["id"] for c in clients}
            approved = {a["id"] for a in record["auth"] if a["status"] == 204}
            denied = (
                ids - approved
                if "business" in record
                else {a["id"] for a in record["auth"] if a["status"] != 204}
            )
            posts = Counter(o["id"] for o in orders if o["method"] == "POST")
            require(
                not denied.intersection(o["id"] for o in orders)
                and all(n == 1 for n in posts.values()),
                "delivery " + arm,
            )
            deliveries += sum(posts.values())
            rejected += len(denied)
        summary[arm] = {
            "session_not_approved": rejected,
            "origin_after_denial": 0,
            "post_receipts": deliveries,
            "duplicate_post": 0,
        }
    # A positive policy check (e.g. a uniform sample) does not establish
    # request-for-request identity. Keep the two allowed differences visible.
    grades = {}
    for profile, rows in distribution["arms"]["C"]["phases"].items():
        for name, c in rows.items():
            x = distribution["arms"]["K"]["phases"][profile][name]
            require(c["status"] == x["status"], name)
            if name == "all-down":
                require(c["body"] == "" and x["body"] == "upstream unavailable", name)
                grade = "expected_difference"
            elif profile in ("random", "implicit", "least_conn", "bare") or c.get(
                "order"
            ) != x.get("order"):
                grade = "policy"
            else:
                require(c["count"] == x["count"], name)
                grade = "matched"
            grades[profile + "/" + name] = grade
    for name in transport["differential_scenarios"]:
        c, x = [samples[arm]["clients"][name] for arm in "CK"]
        if name == "auth-late":
            require([c["status"], x["status"]] == [503, 504], name)
            grade = "expected_difference"
        elif name in ("partial", "h2-one", "h2-three"):
            grade = "policy"
        else:
            require(c["status"] == x["status"], name)
            grade = "matched"
        grades["transport/" + name] = grade
    for name, c in passive["C"].items():
        require(c == passive["K"][name], name)
        grades["active-window/" + name] = "matched"
    require(len(grades) == 59, "distinct protocol conditions")
    return {
        "grades": grades,
        "counts": dict(Counter(grades.values()), failed=0, not_run=0),
        "M29_control": start,
        "distribution": distribution,
        "transport": transport,
        "between_probes": passive,
        "publication": published,
        "distribution_and_transport": summary,
    }


def manual():
    plan = load(DATA / "manual/plan.json")
    rows = load(DATA / "manual/observed.json")
    require(plan["X"] == H["X"] and plan["cli"] == H["cli"], "manual hashes")
    require(
        len(rows) == 8
        and [r["step"] for r in rows] == plan["steps"]
        and [r["generation"] for r in rows] == [1] * 6 + [2, 3]
        and all(
            r["failures"] == 0 and r["receipts"] == expected + [0]
            for r, expected in zip(rows, plan["receipts"], strict=True)
        )
        and rows[0]["toml"] == rows[-1]["toml"] != rows[-2]["toml"],
        "operator steps",
    )
    return [r["step"] for r in rows]


def timing():
    costs = {}
    failed = {"try-transport1", "try-publication1", "try-publication2"}
    previous = {
        "reference",
        "smoke",
        "regression",
        "faults",
        "scope",
        "sessions",
        "go",
        "routes",
        "walkthrough",
        "publication",
        "boundary",
    }
    for p in DATA.rglob("elapsed"):
        name = p.parent.name
        lines = p.read_text().splitlines()
        require((len(lines) > 1) == (name in failed) and name not in costs, name)
        costs[name] = float(lines[-1])
    require(
        costs.keys()
        == failed
        | previous
        | m27_verify.PHASES.keys()
        | m27_verify.EXTRA.keys()
        | {"baseline", "transport", "passive", "distribution", "manual"},
        "all attempts",
    )
    original = load(DATA / "try-transport1/transport.json")
    require(
        original["arms"]["C"]["log_secret_hits"] == 2
        and original["seal"] == sha(DATA / "try-transport1/transport.plan.json"),
        "initial reference alert",
    )
    charged = round(sum(costs.values()) + PLAN["reserve_s"], 2)
    require(
        min(costs.values()) > 0
        and charged <= PLAN["max_s"] == sum(PLAN["budget_s"].values()) == 330,
        "budget",
    )
    return {"attempts_s": costs, "charged_s": charged, "reserve_s": PLAN["reserve_s"]}


def coverage():
    features = load(ROOT / "docs/m22-matrix.json")["features"]
    ledger = {f["id"]: f["after"] for f in features}
    evidence = {
        "A02": "mixed/basic",
        "A03": "rr3 + transport",
        "P01": "static HTTP",
        "P03": "preserve_host",
        "P06": "rr2 rr3",
        "P07": "least_conn dedicated only",
        "P08": "implicit random bare",
        "P11": "first",
        "P15": "serial active checks, schedule differs",
        "P16": "threshold + M25 HTTP + M26 serial",
        "P17": "passive off only, no fail_duration mapping",
        "P18": "native slots only",
        "P19": "zero migrated, native empty safe requests only",
    }
    require(
        len(ledger) == len(features) == 169 and evidence.keys() <= ledger.keys(),
        "feature IDs",
    )
    return {k: {"M22": ledger[k], "scope": v} for k, v in evidence.items()}


def evaluate():
    inputs()
    with (
        patch.object(m28_verify, "H", H),
        patch.object(m28_verify, "DATA", DATA),
        patch.object(m29_verify, "DATA", DATA),
        patch.object(m29_verify, "H", H),
    ):
        return {
            **current(),
            "manual": manual(),
            "time": timing(),
            "features": coverage(),
            "history": {
                "M29": m29_verify.policy(),
                "M28": m29_verify.unchanged(),
                "older": history(),
            },
            "decision": {
                "server": "adopt",
                "migration": "explicit session only, allowlisted pools",
                "production": "hold for independent host",
            },
        }


if __name__ == "__main__":
    print(json.dumps(evaluate(), ensure_ascii=False, indent=2, sort_keys=True))
