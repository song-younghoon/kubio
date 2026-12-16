"""Recompute M31 from peer observations, binding the actual binary and CLI per phase."""

import gzip
import json
import tempfile
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import m26_verify
import m27_verify
import m28_verify
import m29_verify
from m24_verify import regression, run
from m26_model import ROOT, load, require, sha

DATA = ROOT / "bench/results/m31"
PLAN = load(DATA / "plan.json")
BUILD = load(DATA / "build.json")
H = BUILD["sha256"]


def inputs():
    require(
        BUILD["base"] == PLAN["base"] == "205202f60c035a0764fbac1a37a07a33e83e6ae7",
        "base",
    )
    base = load(DATA.parent / "m30/build.json")
    for k in [
        "Cargo.toml",
        "Cargo.lock",
        "rust-toolchain.toml",
        "docs/m22-matrix.json",
    ]:
        require(BUILD["inputs"][k] == base["inputs"][k], k)
    for k, v in {
        "C": "C",
        "M30": "X",
        "M29": "M29",
        "M30_cli": "cli",
        "M27": "M27",
        "M28": "M28",
    }.items():
        require(H[k] == base["sha256"][v], k)
    require(
        H["X"] == H["installed"]
        and H["cli"] == H["installed_cli"]
        and len({H[k] for k in ("X", "lean", "M30")}) == 3,
        "builds",
    )
    require(
        BUILD["rustc"].startswith("rustc 1.100.1 ")
        and BUILD["caddy"].startswith("v2.11.9 ")
        and BUILD["cli"].startswith("kubio-migrate M31 "),
        "pins",
    )
    for path, digest in BUILD["inputs"].items():
        require(sha(ROOT / path) == digest, path)
    with tempfile.TemporaryDirectory() as d:
        cli = Path(d) / "kubio-migrate"
        run("scripts/build_migrate.py", "--out", cli)
        require(sha(cli) == H["cli"], "rebuild")


def history():
    regression(DATA, H, 61)
    for phase in ["smoke", "regression"]:
        require((DATA / phase / "status").read_text() == "passed\n", phase)
    scripts = (
        m27_verify.PHASES
        | m27_verify.EXTRA
        | dict.fromkeys(["contracts", "variants"], "tests/m31_contracts.py")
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
        "rust_per_build": [61, 1],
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


def m30_regression():
    tools = {"kubio": "X", "cli": "cli", "caddy": "C"}
    distribution = phase("distribution", "examples/m30/demo.py", tools)
    transport = phase("transport", "tests/m30_faults.py", tools)
    passive = phase(
        "passive",
        "tests/m30_passive.py",
        {"K": "X", "C": "C", "M29": "M29", "cli": "cli"},
    )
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
    require(
        grades.keys() == load(DATA.parent / "m30/decision.json")["grades"].keys()
        and len(grades) == 59,
        "same 59 conditions",
    )
    return {
        "grades": grades,
        "counts": dict(Counter(grades.values()), failed=0, not_run=0),
        "distribution": distribution,
        "transport": transport,
        "between_probes": passive,
        "distribution_and_transport": summary,
    }


def current():
    tools = {"kubio": "X", "cli": "cli", "caddy": "C"}
    preflight = json.loads(
        run("bench/m31_reference.py", "--audit", DATA / "preflight/preflight.json")
    )
    windows = phase("windows", "examples/m31/demo.py", tools)
    life = phase("life", "tests/m31_life.py", tools)
    require(
        windows["differential"] == 44
        and windows["extra"] == 3
        and len(windows["mutations"]) == 9
        and not windows["uncertain"],
        "windows",
    )
    require(
        len(life["mutations_detected"]) == 9
        and len(life["differential"]) == 12
        and life["expected_difference"] == ["force-identical"],
        "life",
    )
    for arm in ["C", "K", "native", "shared-C"]:
        row = life[arm]
        require(
            not row["post_replays"]
            and not row["unauthorized"]
            and not row["uncertain"],
            "safety",
        )
    require(
        life["C"]["same_after_force"] == "A" and life["K"]["same_after_force"] == "B",
        "forced reload",
    )
    stats = Counter(windows["grades"])
    stats.update(
        "expected_difference" if k in life["expected_difference"] else "matched"
        for k in life["differential"]
    )
    require(
        stats.total() == 56
        and not any(stats[k] for k in ("failed", "uncertain", "not_run")),
        "scored",
    )
    publication = m28_verify.audit("publication", "publication", "bench/m31_guards.py")
    require(
        publication["supported"] == ["passive"]
        and publication["still_blocked"] == 21
        and publication["regression"]
        == publication["unsafe"]
        == publication["secret_hits"]
        == 0,
        "old blocks",
    )
    admin = m28_verify.audit("admin", "admin", "tests/m31_admin.py")
    return {
        "preflight": preflight,
        "window": windows,
        "life": life,
        "admin": admin,
        "counts": dict(stats),
        "publication": publication,
    }


def installed():
    folder = DATA / "demo"
    require(
        (folder / "SHA256SUMS").read_text().splitlines()
        == [H["X"] + "  kubio", H["cli"] + "  kubio-migrate"],
        "installed tools",
    )
    observed = {}
    for line in (folder / "steps.txt").read_text().splitlines():
        if line.startswith("HTTPS "):
            require(
                line.startswith("HTTPS 7 ") and "'matched': 7" in line, "walkthrough"
            )
        elif len(line.split()) == 2:
            current = line
            observed[current] = ""
        else:
            _, index, _, unit, status, peer = line.split(maxsplit=5)
            require(
                int(index) == len(observed[current]) + 1 and unit == "ms", "sequence"
            )
            observed[current] += (
                peer if peer in ("A", "B") else {"503": "!", "403": "-"}[status]
            )
    require(
        observed
        == {
            "off C": "AAAAAA",
            "off K": "AAAAAAAABBB!-AAAA",
            "orders C": "AAABAA",
            "orders K": "AAABAA",
            "refail C": "AAABAB",
            "refail K": "AAABAB",
        },
        "installed flow",
    )
    return observed


def timing():
    costs = {}
    for p in DATA.rglob("elapsed"):
        lines = p.read_text().splitlines()
        label = p.parent.name
        require(len(lines) == 1 and label not in costs, label)
        costs[label] = float(lines[-1])
    groups = {
        "preflight",
        "demo",
        "windows",
        "life",
        "admin",
        "publication",
        "reference",
        "smoke",
        "regression",
        "go",
        "faults",
        "scope",
        "sessions",
        "boundary",
        "routes",
        "walkthrough",
        "distribution",
        "transport",
        "passive",
    }
    require(
        costs.keys() == groups | m27_verify.PHASES.keys() | m27_verify.EXTRA.keys(),
        "all phases",
    )
    charged = round(sum(costs.values()) + PLAN["reserve_s"], 2)
    require(
        min(costs.values()) > 0
        and charged <= PLAN["cap_s"] == sum(PLAN["budget_s"].values()) == 330,
        "budget",
    )
    return {"charged_s": charged, "reserve_s": PLAN["reserve_s"], "attempts_s": costs}


def evaluate():
    inputs()
    matrix = {
        x["id"]: x["after"] for x in load(ROOT / "docs/m22-matrix.json")["features"]
    }
    require(len(matrix) == 169, "M22")
    features = {
        "A03": "fixed session gate",
        "P11": "first A-B-A",
        "P15": "serial active probes",
        "P16": "M25 HTTP, M26 counting",
        "P17": "independent windows on static authenticated pools only",
        "P18": "native limit only",
        "P19": "no migrated retries",
    }
    with (
        patch.object(m28_verify, "DATA", DATA),
        patch.object(m28_verify, "H", H),
        patch.object(m29_verify, "DATA", DATA),
        patch.object(m29_verify, "H", H),
    ):
        return {
            **current(),
            "time": timing(),
            "installed": installed(),
            "features": {
                k: {"M22": matrix[k], "scope": v} for k, v in features.items()
            },
            "history": {
                "M30": m30_regression(),
                "M29": m29_verify.policy(),
                "M28": m29_verify.unchanged(),
                "older": history(),
            },
            "decision": {
                "server": "adopt explicit per-origin window",
                "cli": "session, dedicated targets only; reload behavior differs",
                "cutover": "hold for independent host",
            },
        }


if __name__ == "__main__":
    print(json.dumps(evaluate(), ensure_ascii=False, indent=2, sort_keys=True))
