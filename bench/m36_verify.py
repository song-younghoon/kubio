"""Rebuild the M36 decision offline. No executable, git history or live host required."""

import csv
import hashlib
import io
import json
import subprocess
import tempfile
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from statistics import median as med

import m36_bridge
import m36_cold
import m36_contract
import m36_fixed
import m36_life_check
import m36_perf_verify
from experiment import digest
from m36_diag import template
from m36_freeze import BASE, K, X, criteria, inputs
from m36_memory import validate
from m36_run import LIMITS, POLICY

HERE = Path(__file__).parent
ROOT = HERE / "results/m36"


def read(p):
    return json.loads(p.read_bytes())


def history():
    with (HERE / "results/m35/samples.csv").open() as f:
        samples = [r for r in csv.DictReader(f) if r["group"] == "main"]
    assert len(samples) == 24
    result = {}
    for case, expected in zip(
        "FWH", [(1758, 18.24), (1422.5, 8.61), (1247.5, 12.35)], strict=True
    ):
        pairs = []
        for b in range(1, 5):
            group = {
                r["arm"]: r
                for r in samples
                if r["case"] == case and int(r["block"]) == b
            }
            x, k = (int(group[a]["pss"]) for a in "XK")
            fd = [int(group[a]["fds"]) for a in "XK"]
            assert k > x and (case != "H" or fd == [77, 77])
            pairs.append(
                {"x": x, "k": k, "kib": k - x, "pct": 100 * (k - x) / x, "fd": fd}
            )
        kib = med(p["kib"] for p in pairs)
        pct = med(p["pct"] for p in pairs)
        assert (kib, round(pct, 2)) == expected
        result[case] = {"kib": kib, "pct": pct, "pairs": pairs}
    return result


def state(s, n, c, active):
    assert (
        s["pools"],
        s["generation"],
        s["ready"],
        s["connections"],
        s["active_requests"],
        s["upstream_in_use"],
        s["upstream_waiting"],
        s["retired_generations"],
    ) == (n, 1, 1, c, active, active, 0, 0)


def check_trial(job, r, maps):
    a, n, t, k = (job[x] for x in ("arm", "pools", "routes", "kind"))
    assert r["job"] == {key: v for key, v in job.items() if key != "input"}
    assert job["input"] == template(n, t, k)
    config = (
        job["input"]
        .replace("@FRONT@", str(r["front"]))
        .replace("@ORIGIN@", str(r["origin"]))
    )
    assert r["config"] == hashlib.sha256(config.encode()).hexdigest()
    assert r["closed"] and r["same_image"] == 1 and r["begin"] < r["listen"]
    expected = {"ready": (0, 0, 0)}
    requests = []
    if k.startswith("connections"):
        c = int(k[11:])
        requests = ["/p00"] * c
        expected.update(idle=(c, 0, 0), active=(c, c, c), returned=(c, 16, c))
    elif k in ("base", "pool"):
        if n:
            requests = ["/p00"] * 17 if k == "base" else [f"/p{i:02}" for i in range(t)]
        expected.update(first=(1, int(n > 0), int(n > 0)), used=(1, n, len(requests)))
        assert (
            r["points"][0]["rows"][0]["end_ns"]
            < r["start_first"]
            < r["first"]
            <= r["points"][1]["t0"]
        )
        if k == "pool":
            expected["queried"] = expected["used"]
            state(r["state"], n, 1, 0)
    else:
        assert k in ("tls", "tls_ca")
    assert [p for p, _ in r["receipts"]] == requests
    assert len({port for _, port in r["receipts"]}) == (
        c if k.startswith("connections") else n if requests else 0
    )
    assert [p["name"] for p in r["points"]] == list(expected)
    result = {"arm": a, "n": n, "r": t, "kind": k, "block": job["block"], "phases": {}}
    prev = r["listen"]
    ids = set()
    for p in r["points"]:
        name = p["name"]
        assert (
            prev <= p["t0"]
            and (p["clients"], p["origins"], p["calls"]) == expected[name]
        )
        if k.startswith("connections") and name != "ready":
            state(p["status"], 1, c, c if name == "active" else 0)
        prev = p["t0"]
        assert len(p["rows"]) == (3 if name == "used" else 1)
        for i, s in enumerate(p["rows"]):
            validate(s)
            assert (
                s["phase"] == name and s["t_ns"] - prev >= (20 if i else 40) * 1000000
            )
            assert ("maps" in s) == (maps and i == 0)
            ids.add((s["pid"], s["start"], s["scope"]))
            prev = s["end_ns"]
        m = sorted(p["rows"], key=lambda x: x["pss"])[len(p["rows"]) // 2]
        result["phases"][name] = {
            field: m[field]
            for field in [
                "pss",
                "file",
                "anon",
                "shmem",
                "fd",
                "threads",
                "rss",
                "cgroup",
            ]
        }
        result["phases"][name]["raw"] = [s["pss"] for s in p["rows"]]
        # The heavy mapping read follows only the first rollup, not its median.
        if maps:
            result["phases"][name].update(
                maps=p["rows"][0]["maps"], mapped_pss=p["rows"][0]["pss"]
            )
    assert len(ids) == 1
    return result, ids.pop(), prev


def checkpoints(root, key, build):
    seal = root / f"{key}.plan.json"
    plan = read(seal)
    data = read(root / f"{key}.json")
    assert data["plan"] == digest(seal) and "error" not in data
    assert all(digest(HERE / f) == v for f, v in plan["inputs"].items())
    assert (plan["settle_ms"], plan["gap_ms"], plan["replicates"], plan["maps"]) == (
        40,
        20,
        3,
        key != "pools",
    )
    if key == "pools":
        expect = [
            (a, n, n, "pool", i)
            for n in [1, 16, 64]
            for i, pair in enumerate(["KK", "KB", "BK", "BK", "KB"])
            for a in pair
        ]
    elif key == "diag":
        expect = [(a, n, 1, "base", 0) for n in [0, 1] for a in "XKKX"]
        expect += [("K", 1, 1, f"connections{c}", 0) for c in (32, 128)]
        expect += [("K", n, r, "pool", 0) for r in (16, 64) for n in (1, r)]
        expect += [("X", 64, 64, "pool", 0)] + [
            ("K", n, 64, k, 0) for k in ("tls", "tls_ca") for n in (1, 64)
        ]
    else:
        assert plan["jobs"] == m36_bridge.jobs()
        expect = [
            (x["arm"], x["pools"], x["routes"], x["kind"], 0) for x in plan["jobs"]
        ]
    assert plan["versions"] == {a: build["arms"][a]["sha256"] for a, *_ in expect}
    assert [
        tuple(j[k] for k in ("arm", "pools", "routes", "kind", "block"))
        for j in plan["jobs"]
    ] == expect
    results = []
    seen = set()
    prev = 0
    for j, r in zip(plan["jobs"], data["rows"], strict=True):
        assert r["begin"] > prev
        sample, ident, prev = check_trial(j, r, plan["maps"])
        assert ident not in seen
        seen.add(ident)
        results.append(sample)
    return results


def pools(rows):
    groups = {}
    for n in (1, 16, 64):
        jobs = [j for j in rows if j["n"] == n]
        pairs = []
        for i in range(5):
            j = jobs[2 * i : 2 * i + 2]
            k, b = sorted(j, key=lambda x: x["arm"], reverse=True)
            x, y = [item["phases"]["used"] for item in (k, b)]
            pairs.append(
                dict(
                    order="".join(m["arm"] for m in j),
                    k=x["pss"],
                    b=y["pss"],
                    pct=100 * (x["pss"] - y["pss"]) / x["pss"],
                    **{key: x[key] - y[key] for key in ("pss", "file", "anon")},
                )
            )
        group = {
            f: med(p[f] for p in pairs[1:])
            for f in ("pss", "pct", "file", "anon", "k", "b")
        }
        group.update(
            pairs=pairs,
            wins=sum(p["pss"] > 0 for p in pairs[1:]),
            regressions=sum(p["pct"] < -5 for p in pairs[1:]),
        )
        groups[str(n)] = group
    return groups


def tamper(root):
    job = read(root / "pools.plan.json")["jobs"][-1]
    orig = read(root / "pools.json")["rows"][-1]
    cases = {
        "missing": lambda r: r["points"][2]["rows"].pop(),
        "unused_pool": lambda r: r["receipts"].pop(),
        "wrong_hash": lambda r: r.update(config="bad"),
        "retired": lambda r: r["state"].update(retired_generations=1),
        "block": lambda r: r["job"].update(block=1),
    }
    results = []
    for tag, alter in cases.items():
        r = deepcopy(orig)
        alter(r)
        try:
            check_trial(job, r, False)
        except (AssertionError, ValueError):
            results.append(tag)
        else:
            raise AssertionError(tag)
    return results


def time_spent(root, frozen):
    policy = read(root / "plan.json")
    assert (
        policy == POLICY
        and sum(policy["caps"].values()) + policy["reserve"] + policy["outside"] == 330
    )
    phases = sorted((read(f) for f in root.glob("*.wall.json")), key=lambda s: s["utc"])
    spent = {}
    end = 0
    assert [p["phase"] for p in phases] == [
        "diag",
        "bridge",
        "contract",
        "life",
        "pools",
        "perf",
        "cold",
        "fixed",
    ]
    for r in phases:
        name = r["phase"]
        start = datetime.fromisoformat(r["utc"]).timestamp()
        assert start >= end and r["ok"] and not r["active"]
        assert [(s["dry"], s["code"]) for s in r["steps"]] == [(True, 0), (False, 0)]
        assert sum(s["seconds"] for s in r["steps"]) <= r["seconds"] <= LIMITS[name]
        assert abs(325 - sum(spent.values()) - r["remaining"]) < 1e-5
        spent[name] = r["seconds"]
        end = start + r["seconds"]
        if name == "diag":
            assert end < datetime.fromisoformat(frozen).timestamp()
        else:
            assert start > datetime.fromisoformat(frozen).timestamp()
    assert spent["perf"] + spent["fixed"] <= 169 and sum(spent.values()) <= 325
    assert spent["cold"] + spent["contract"] <= 36
    return {
        "steps": spent,
        "wall": sum(spent.values()),
        "L2": spent["perf"] + spent["fixed"],
        "with_margin": sum(spent.values()) + 5,
    }


def check_build(root, build, chosen):
    arms = build["arms"]
    assert build["base"] == BASE and build["criteria"] == criteria()
    assert build["candidate"] == digest(root / "candidate.patch")
    assert build["diagnostic"] == digest(root / "diag.json")
    assert build["tools"]["rustc"].startswith("rustc 1.100.1 ")
    assert build["env"] == {
        "CARGO_BUILD_JOBS": 10,
        "flags": ["--locked", "--release", "--offline"],
        "RUSTFLAGS": None,
        "PGO": False,
    }
    for a, commit in {
        "X": X,
        "K": K,
        "B": K,
        "lean": K,
        **m36_bridge.REVISIONS,
    }.items():
        assert arms[a]["commit"] == commit and arms[a]["features"] == (
            ["http3"] if a != "lean" else []
        )
    assert arms["lean"]["inputs"] == arms["B"]["inputs"]
    assert inputs(Path(".")) == arms[chosen]["inputs"], "working product differs"
    other = "K" if chosen == "B" else "B"
    with tempfile.TemporaryDirectory() as tmp:
        for f in ("src/proxy.rs", "src/proxy/transport.rs"):
            p = Path(tmp) / f
            p.parent.mkdir(exist_ok=True, parents=True)
            p.write_bytes(Path(f).read_bytes())
        cmd = ["git", "apply", "--no-index"] + (["--reverse"] if chosen == "B" else [])
        subprocess.run(
            cmd, cwd=tmp, input=(root / "candidate.patch").read_bytes(), check=True
        )
        alt = dict(arms[chosen]["inputs"])
        alt.update(
            {str(p.relative_to(tmp)): digest(p) for p in Path(tmp).rglob("*.rs")}
        )
        assert alt == arms[other]["inputs"]
    data = read(root / "perf.plan.json")["meta"]
    for a in "XKB":
        assert data["env"]["executable"][a] == {
            k: arms[a][k] for k in ("sha256", "bytes")
        }
        assert all(
            arms[a]["inputs"][k] == v for k, v in data["builds"][a]["inputs"].items()
        )


def checkpoints_csv(root):
    """One rollup per row. Cgroup numbers are bytes, process memory is KiB."""
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    identity = ("arm", "kind", "routes", "pools", "block")
    fields = (
        "phase",
        "t_ns",
        "end_ns",
        "pid",
        "start",
        "unit",
        "rss",
        "pss",
        "anon",
        "file",
        "shmem",
        "clean",
        "dirty",
        "fd",
        "threads",
        "scope",
        "cgroup_unit",
    )
    cg = ("current", "peak", "anon", "file", "sock")
    writer.writerow(
        [
            "suite",
            "ordinal",
            *identity,
            "downstream",
            "upstream",
            "receipts",
            *fields,
            *("cg_" + k for k in cg),
        ]
    )
    for suite in ("diag", "bridge", "pools"):
        for i, row in enumerate(read(root / (suite + ".json"))["rows"], 1):
            for point in row["points"]:
                for sample in point["rows"]:
                    writer.writerow(
                        [
                            suite,
                            i,
                            *(row["job"][k] for k in identity),
                            point["clients"],
                            point["origins"],
                            point["calls"],
                            *(sample[k] for k in fields),
                            *(sample["cgroup"][k] for k in cg),
                        ]
                    )
    return output.getvalue()


def verify(root=ROOT, *, export=False):
    build = read(root / "build.json")
    duration = time_spent(root, build["time"])
    history_data = history()
    diag, bridge, scored = [
        checkpoints(root, label, build) for label in ("diag", "bridge", "pools")
    ]
    groups = pools(scored)
    primary = groups["64"]
    noise = abs(primary["pairs"][0]["pct"])
    passed = (
        primary["pss"] >= 1024
        and primary["pct"] >= 5
        and primary["wins"] >= 3
        and primary["pct"] > noise
    )
    perf = m36_perf_verify.verify(root)
    life = m36_life_check.verify(root)
    contract = m36_contract.verify(root)
    cold = m36_cold.verify(root)
    for a in "KB":
        assert contract["builds"][a] == perf["sha256"][a] == life["binaries"][a]
    # These are debug integration test executables, not the release binaries.
    assert len(set(contract["builds"].values())) == 6
    assert not set(contract["builds"].values()) & {build["arms"]["lean"]["sha256"]}
    errors = list(perf["errors"])
    if not passed:
        errors.append("primary")
    for n in ("1", "16"):
        if groups[n]["regressions"] >= 3:
            errors.append("pss " + n)
    holds = perf["holds"] + ["cold " + x for x in cold["alerts"]]
    decision = "reject" if errors else "hold" if holds else "adopt"
    product = "B" if decision == "adopt" else "K"
    check_build(root, build, product)
    fixed = m36_fixed.verify(root)
    for name, text in (
        ("checkpoints.csv", checkpoints_csv(root)),
        ("fixed.csv", m36_perf_verify.csv_rows(fixed["extra"])),
    ):
        path = root / name
        if export and not path.exists():
            with path.open("x") as f:
                f.write(text)
        assert path.read_text() == text, name
    return {
        "decision": decision,
        "product": product,
        "primary": passed,
        "stops": errors,
        "holds": holds,
        "budget": duration,
        "history": history_data,
        "fixed": fixed,
        "diag": diag,
        "bridge": bridge,
        "pools": groups,
        "scored": scored,
        "life": life,
        "contract": contract,
        "cold": cold,
        "perf": perf,
        "negative": tamper(root),
    }


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("run without -O")
    print(
        json.dumps(
            verify(), sort_keys=True, ensure_ascii=False, indent=2, allow_nan=False
        )
    )
