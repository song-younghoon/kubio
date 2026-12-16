"""Replay sealed M29 observations offline, independently of the migration trace."""

import json
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import m26_verify
import m27_verify
import m28_guards
import m28_verify
from m24_verify import regression, run
from m26_model import ROOT, load, require, sha

DATA = ROOT / "bench/results/m29"
BASE = DATA.parent / "m28"
PLAN = load(DATA / "plan.json")
BUILD = load(DATA / "build.json")
H = BUILD["sha256"]


def inputs():
    require(
        BUILD["base"] == PLAN["base"] == "6822bfdb8670134be5627f84df077b6b3aad1bf9",
        "baseline",
    )
    old = load(BASE / "build.json")
    for k in (
        "Cargo.lock",
        "Cargo.toml",
        "rust-toolchain.toml",
        "docs/m22-matrix.json",
    ):
        require(old["inputs"][k] == BUILD["inputs"][k], k)
    for k, v in {"C": "C", "M28": "X", "M28_cli": "cli", "M27": "M27"}.items():
        require(old["sha256"][v] == H[k], k)
    require(
        BUILD["rustc"].startswith("rustc 1.100.1 ")
        and BUILD["caddy"].startswith("v2.11.9 "),
        "versions",
    )
    require(len({H[k] for k in ("X", "M28", "lean")}) == 3, "build separation")
    for p, digest in BUILD["inputs"].items():
        require(sha(ROOT / p) == digest, p)
    with tempfile.TemporaryDirectory() as tmp:
        exe = Path(tmp) / "kubio-migrate"
        run("scripts/build_migrate.py", "--out", exe)
        require(sha(exe) == H["cli"], "deterministic zipapp")
        return probe_cli(exe)


def probe_cli(exe):
    """Recheck trace fields and the actual outstanding multi-origin limitation."""
    src = exe.parent / "Caddyfile"
    for p in ("leaf.key", "leaf.pem"):
        (src.parent / p).touch()
    rows = {}
    for k, body in {
        "rewrite": m28_guards.variants("")["rewrite"],
        "wrong-order": m28_guards.variants("")["wrong-order"],
        "two-upstreams": m28_guards.source().replace(
            m28_guards.PROXY, m28_guards.PROXY + " 127.0.0.1:9102"
        ),
        "round-robin": m28_guards.source().replace(
            m28_guards.PROXY,
            m28_guards.PROXY
            + " 127.0.0.1:9102 {\n lb_policy round_robin\n health_uri /ready\n }",
        ),
    }.items():
        src.write_text(body)
        cmd = [
            exe,
            "inspect",
            src,
            *m28_guards.MAPPING,
            *m28_guards.SESSION,
            "--format",
            "json",
        ]
        p = subprocess.run(cmd, capture_output=True, check=False, timeout=5)
        require(p.returncode == (0 if k == "rewrite" else 2), k)
        info = json.loads(p.stdout)
        m28_guards.VALIDATOR.validate(info)
        if k == "rewrite":
            (branch,) = [r["branch"] for r in info["items"] if "branch" in r]
            require(
                branch["rank"] == 1
                and branch["auth"] == "session"
                and branch["path"] == "/public"
                and branch["transform"] == "after_auth"
                and branch["verify"] == "/verify",
                "trace",
            )
            rows[k] = branch
        else:
            reason = "session_scope" if k == "wrong-order" else "session_proxy"
            require(any(r["code"] == reason for r in info["items"]), k)
            rows[k] = reason
    return rows


def history():
    regression(DATA, H, 51)
    for phase in ["smoke", "regression"]:
        require((DATA / phase / "status").read_text() == "passed\n", phase)
    scripts = (
        m27_verify.PHASES
        | m27_verify.EXTRA
        | dict.fromkeys(["contracts", "variants"], "tests/m29_contracts.py")
    )
    old = {"negative": "M24", "selection": "M25", "guards": "M26"}
    out = {
        k: m28_verify.audit(k, "auth" if k == "https" else k, s, old=old.get(k))
        for k, s in scripts.items()
    }
    with patch.object(m26_verify, "DATA", DATA), patch.object(m27_verify, "DATA", DATA):
        m26_verify.serial(out["serial"], load(BASE.parent / "m26/model.json"))
        out["services"] = m26_verify.services()
        m27_verify.verify_auth(out)
    previous = load(BASE / "decision.json")["regression"]
    for k in ("services", "negative", "selection"):
        require(out[k] == previous[k], k)
    require(
        load(DATA / "negative/negative.json")["blocked"]
        == load(BASE / "negative/negative.json")["blocked"],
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
        "rust_per_build": [51, 1],
    }


def unchanged():
    prior = load(BASE / "decision.json")
    reference = load(DATA / "reference/reference.json")
    for k, expected in [("C", "C"), ("legacy", "X")]:
        old = load(BASE / "sealed-reference/reference.json")[k]
        require(
            reference[k]["sha256"] == H[expected]
            and all(
                reference[k][j] == old[j]
                for j in old
                if j not in ("binary", "sha256", "config")
            ),
            k,
        )
    receipts = m28_verify.audit("sessions", "auth", "tests/m28_https.py")
    require(receipts == prior["sessions"], "M28 session receipts by case")
    scope = m28_verify.audit("scope", "scope", "tests/m28_scope.py")
    require(
        all(
            v == scope[k]
            for k, v in prior["scope"].items()
            if k not in ("X", "config", "seal")
        ),
        "isolation",
    )
    faults = m28_verify.audit("faults", "faults", "tests/m28_faults.py")
    before, now = [load(d / "faults/faults.json") for d in (BASE, DATA)]
    for field in ("auth", "business", "clients"):
        attrs = ("id", "status") if field == "clients" else ("id",)

        def project(row, field=field, attrs=attrs):
            return sorted(tuple(x[k] for k in attrs) for x in row[field])

        require(project(before) == project(now), field)
    require(
        now["invalid"].keys() == before["invalid"].keys()
        and faults["invalid_pairs"] == 15
        and faults["requests"] == 23,
        "invalids",
    )
    return {
        "legacy": True,
        "sessions": prior["paired"],
        "faults": faults,
        "scope": len(scope["status"]),
        "unchanged_session_cases": sorted(receipts["cases"]),
        "unchanged_faults": {r["id"]: r["status"] for r in now["clients"]},
        "unchanged_invalid": sorted(now["invalid"]),
        "unchanged_scope": load(DATA / "scope/scope.plan.json")["names"],
    }


def guards():
    plan = load(DATA / "prior/guards.plan.json")
    require(
        plan["sha256"] == {"cli": H["M28_cli"], "X": H["M28"], "old": H["M27"]},
        "prior guards",
    )
    prior = json.loads(
        run("bench/m28_guards.py", "--audit", DATA / "prior/guards.json")
    )
    require(prior == load(BASE / "decision.json")["publication"], "prior publication")
    result = m28_verify.audit("publication", "publication", "bench/m29_guards.py")
    before = load(DATA / "prior/guards.json")
    after = load(DATA / "publication/publication.json")
    require(
        after["source_hashes"]["rewrite"]
        == load(DATA / "routes/routes.plan.json")["previous"],
        "same rewrite",
    )
    result["cases"] = {
        k: {
            "before": v[0]["code"],
            "now": after["guards"][k][0]["code"] if k != "rewrite" else "published",
        }
        for k, v in before["guards"].items()
    }
    return result


def policy():
    routes = m28_verify.audit("routes", "routes", "tests/m29_https.py")
    require(
        routes["shared"] == 79
        and routes["matched"] == 78
        and routes["kubio_only"] == 4,
        "routing scope",
    )
    runs = load(DATA / "routes/routes.json")["runs"]
    for key in ("literal-wide", "literal-narrow", "sorted-wide", "sorted-narrow"):
        order = ["/api/admin/*", "/api/*"]
        if key == "literal-wide":
            order.reverse()
        require(runs[key]["configs"][0]["adapter_paths"] == order, key)
    path = DATA / "walkthrough/walkthrough.json"
    tools = load(path.with_suffix(".plan.json"))["tools"]
    require(
        tools["kubio"]["sha256"] == H["X"] and tools["cli"]["sha256"] == H["cli"],
        "lifecycle tools",
    )
    life = json.loads(run("tests/m29_life.py", "--audit", path))
    require(life["cases"] == 19 and life["generation_mutation_rejected"], "generation")
    boundary = m28_verify.audit("boundary", "boundary", "tests/m29_boundary.py")
    return {"routes": routes, "lifecycle": life, "native_limit": boundary}


def examples():
    for stage in ("try-manual1", "manual"):
        spec = load(DATA / stage / "plan.json")
        rows = load(DATA / stage / "observed.json")
        require(spec["cli"] == H["cli"] and spec["X"] == H["X"], "installed tools")
        require(
            [r["generation"] for r in rows] == [1, 2, 2, 3]
            and [r["failures"] for r in rows] == [0, 0, 1, 1]
            and [r["samples"] for r in rows] == [4, 4, 2, 2]
            and [r["step"] for r in rows] == ["v1", "v2", "rejected", "restore"]
            and rows[0]["toml"] == rows[-1]["toml"]
            and len({r["toml"] for r in rows}) == 3,
            "manual workflow",
        )
    return {"samples": 12, "generation": [1, 2, 2, 3], "repeated": True}


def coverage():
    # Link evidence, not feature totals: one case can cover multiple features.
    ids = {
        "R01": ["sorted-wide", "sorted-narrow"],
        "R02": ["literal-wide", "literal-narrow"],
        "R03": ["h1-public", "h1-orders", "h1-admin", "h1-deny"],
        "R04": ["strip-before-root", "strip-before-once"],
        "R05": ["literal-wide", "before-original", "after-original"],
        "M02": ["api-root", "suffix", "slash"],
        "M03": ["api-slash", "api-admin", "api-admin-slash"],
        "M04": ["api-case", "case", "encoded"],
        "M05": ["no-unsafe-fallback", "no-unicode-fallback"],
        "M06": ["and-all", "and-method", "and-head"],
        "M07": ["and-all", "and-field", "and-missing-field"],
        "M08": ["and-value", "and-repeated", "and-semicolon-context"],
        "M09": ["and-all", "and-path"],
        "M22": ["api-other", "strip-before-base"],
        "U03": ["vertical", "replace", "delete", "before-replace", "m28-rewrite"],
        "U04": ["strip-after-root", "strip-after-once", "strip-after-encoded"],
        "A01": ["M22/streams"],
        "A02": ["basic-id", "basic-wrong", "session-wrong"],
        "A03": ["deny-403", "before-changed", "after-changed", "session-id"],
        "H01": ["vertical", "session-id", "basic-id"],
        "H02": ["public-shared", "basic-id", "alias-admin"],
    }
    matrix = load(ROOT / "docs/m22-matrix.json")["features"]
    ledger = {f["id"]: f["after"] for f in matrix}
    cases = load(DATA / "routes/routes.plan.json")["cases"]
    require(
        len(ledger) == len(matrix) == 169 and ids.keys() <= ledger.keys(), "M22 ids"
    )
    return {
        k: {
            "M22": ledger[k],
            "cases": {
                name: (
                    "existing"
                    if name == "M22/streams"
                    else "kubio_only"
                    if cases[name]["only_x"]
                    else "paired"
                )
                for name in group
            },
        }
        for k, group in ids.items()
    }


def timing():
    times = {
        p.parent.name: float(p.read_text().splitlines()[-1])
        for p in DATA.rglob("elapsed")
    }
    phases = (
        set(m27_verify.PHASES)
        | set(m27_verify.EXTRA)
        | {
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
            "try-demo1",
            "try-manual1",
            "manual",
            "try-routes1",
            "try-boundary1",
        }
    )
    require(set(times) == phases and min(times.values()) > 0, "attempt coverage")
    charged = round(sum(times.values()) + PLAN["reserve_s"], 2)
    require(
        charged <= PLAN["max_s"] == sum(PLAN["budget_s"].values()) == 330, "time cap"
    )
    return {"phase_s": times, "reserve_s": PLAN["reserve_s"], "charged_s": charged}


def evaluate():
    # Reuse the historical join functions without changing historical inputs.
    with patch.object(m28_verify, "DATA", DATA), patch.object(m28_verify, "H", H):
        return {
            "probe": inputs(),
            "M28": unchanged(),
            "publication": guards(),
            "older": history(),
            **policy(),
            "time": timing(),
            "manual": examples(),
            "features": coverage(),
            "decision": {
                "server": "adopt",
                "migration": "explicit --auth-input session, verified subset",
                "traffic": "hold independent host",
            },
        }


if __name__ == "__main__":
    print(json.dumps(evaluate(), indent=2, sort_keys=True, ensure_ascii=False))
