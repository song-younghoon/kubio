"""Offline audit. Requires the M37 tree and disposable storage, no service or Git history."""

import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import m37_edge
import m37_grpc
from experiment import digest
from m36_contract import REGRESS
from m37_perf_verify import markdown as perf_tables
from m37_perf_verify import verify as score
from m37_run import CAPS, EXTRA, ROOT

sys.path.insert(0, str(ROOT))
from examples.m35 import replay as baseline
from examples.m37 import replay as shop


def read(p):
    return json.loads(p.read_bytes())


def inputs(folder):
    return {
        str(f.relative_to(folder)): digest(f)
        for f in [
            folder / "Cargo.toml",
            folder / "Cargo.lock",
            folder / "rust-toolchain.toml",
            *(folder / "src").rglob("*.rs"),
        ]
    }


def sources(d, adopt):
    builds = read(d / "perf.plan.json")["meta"]["builds"]
    assert inputs(ROOT) == builds["N" if adopt else "K"]["inputs"]
    if not adopt:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            shutil.copytree(ROOT / "src", dest / "src")
            for name in ["Cargo.toml", "Cargo.lock", "rust-toolchain.toml"]:
                shutil.copy(ROOT / name, dest / name)
            subprocess.run(
                ["git", "apply", "--no-index", d / "candidate.patch"],
                cwd=dest,
                check=True,
            )
            assert inputs(dest) == builds["N"]["inputs"]
    details = read(d / "build.json")
    assert all(digest(ROOT / path) == sha for path, sha in details["tools"].items())
    assert (
        details["release"]["K"]
        == read(d / "perf.plan.json")["meta"]["env"]["executable"]["K"]["sha256"]
    )
    assert (
        details["release"]["N"]
        == read(d / "perf.plan.json")["meta"]["env"]["executable"]["N0"]["sha256"]
    )
    assert details["lock"] == digest(ROOT / "Cargo.lock") and details[
        "patch"
    ] == digest(d / "candidate.patch")
    assert details["release"]["product"] == details["release"]["N" if adopt else "K"]
    assert details["release"]["lean"] not in (
        details["release"]["K"],
        details["release"]["N"],
    )
    assert details["unit"] == {"N": 85, "lean": 85}
    return details["release"]


def clocks(d, sha):
    plan = read(d / "plan.json")
    assert plan["base"] == "f0a8b3a59d5a13a096a9b9c2ba0ebe22ee5dd9df"
    assert plan["perf"]["main"] == ["KN", "NK", "NK", "KN"]
    assert plan["perf"]["enabled"] == ["H:N0N1", "H:N1N0"]
    assert (
        plan["perf"]["connections"] == {"F": 32, "H": 32, "W": 128}
        and plan["perf"]["F"] == 12000
    )
    assert (
        plan["limits"]["total_clients"] == 262144
        and plan["limits"]["max_clients"] == 65536
    )
    assert {k: plan["seconds"][k] for k in CAPS} == CAPS
    logs = sorted((read(p) for p in d.glob("*.wall.json")), key=lambda r: r["utc"])
    result = {}
    extra = read(d / "supplement.json")
    assert {extra["phase"]: extra["cap_s"]} == EXTRA
    assert extra["cap_s"] <= plan["seconds"]["retry_cleanup"]
    finish = 0
    seconds = 0
    for row in logs:
        name = row["phase"]
        start = datetime.fromisoformat(row["utc"]).timestamp()
        assert start >= finish - 0.01 and abs(row["remaining"] + seconds - 325) < 1e-6
        assert (
            row["binary"] == sha
            and not row["active"]
            and row["cap"] <= row["remaining"]
        )
        assert 0 < row["seconds"] <= row["cap"] <= (CAPS | EXTRA)[name]
        if name != "smoke":
            dry, actual = row["steps"]
            assert dry["dry"] and not dry["code"] and not actual["dry"]
            assert (actual["code"] == 0) == row["ok"]
        result.setdefault(name, []).append(row["seconds"])
        assert row["attempt"] == len(result[name])
        assert row["ok"] == (name != "edge" or row["attempt"] == 2)
        finish = start + row["seconds"]
        seconds += row["seconds"]
    assert (
        set(result) == set(CAPS | EXTRA) and len(logs) == 7 and len(result["edge"]) == 2
    )
    assert sum(result["smoke"]) <= 30 and sum(result["perf"]) <= 180 and seconds <= 325
    return {
        "attempts": result,
        "total": round(seconds, 4),
        "with_reserve": round(seconds + 5, 4),
    }


def smoke(d, sha, elapsed):
    seal = read(d / "smoke.plan.json")
    suites = read(d / "smoke.json")
    assert seal["binary"]["B"] == sha and seal["markers"] == REGRESS
    assert set(suites) == set(REGRESS)
    for key, row in suites.items():
        assert (
            row["exit"] == 0
            and row["markers"] == REGRESS[key]
            and 0 < row["elapsed_us"] <= elapsed * 1e6
        )
    edge = suites["m21_edges"]
    assert (
        edge["slots"] == [128, 128, 127, 128, 0]
        and edge["refused"] == 503
        and edge["post"] == [1, 1]
    )
    return sorted(suites)


def table(d):
    from statistics import median

    record = read(d / "table.json")
    rows = record["rows"]
    assert len(rows) == 4
    for r in rows:
        assert r["counts"] == {
            "name": "virtual",
            "entries": 65536,
            "allowed": 131072,
            "limited": 0,
            "saturated": 65536,
            "reclaimed": 65536,
            "max_clients": 65536,
        }
        assert len(r["ns"]) == 3 and all(v > 0 for v in r["ns"])
    return {
        "entries": sum(r["counts"]["entries"] for r in rows),
        "ns_per_call": [
            round(median(r["ns"][i] for r in rows) / 65536, 2) for i in range(3)
        ],
        "growth_kib": [
            end - start
            for start, end in zip(
                record["before_kib"], rows[-1]["pss_kib"], strict=True
            )
        ],
    }


def verify(d):
    if not __debug__:
        raise ValueError("enable assertions")
    perf = score(d)
    adopt = not (perf["errors"] or perf["holds"])
    builds = sources(d, adopt)
    sha = builds["N"]
    times = clocks(d, sha)
    attempts = times["attempts"]
    suites = smoke(d, sha, attempts["smoke"][0])
    failure = read(d / "edge.json")
    assert failure["binary"] == sha and failure["plan"] == read(d / "edge.plan.json")
    assert (
        failure["requests"][-1]["id"] == "post-denied"
        and failure["requests"][-1]["status"] == 403
    )
    assert not any(r["id"].startswith("post-") for r in failure["receipts"])
    assert failure["plan"]["inputs"] == m37_edge.plan()["inputs"]
    assert read(d / "edge-2/edge.plan.json") == m37_edge.plan()
    edge = m37_edge.verify(d / "edge-2")
    assert (d / "grpc.plan.json").is_file() and (d / "shop.plan.json").is_file()
    rpc = m37_grpc.verify(d)
    assert rpc["binary"] == sha and rpc["seconds"] <= attempts["grpc"][0]
    scene = shop.verify(d)
    prior = baseline.audit(d / "orders.json")
    assert prior["contracts"] == 19 and scene["contracts"] == 31
    assert read(d / "orders.json")["binary"] == scene["binary"] == edge["binary"] == sha
    assert not read(d / "orders.json")["mixed"]
    assert perf["elapsed_s"] <= attempts["perf"][0]
    assert (
        scene["seconds"] <= attempts["shop"][0]
        and edge["seconds"] <= attempts["edge"][1]
    )
    assert read(d / "orders.json")["elapsed"] <= attempts["orders"][0]
    report = (ROOT / "bench/M37.md").read_text()
    assert perf_tables(perf).strip() in report and shop.markdown(scene) in report
    assert (
        m37_edge.markdown(edge)
        .strip()
        .replace("results/m37/edge.json", "results/m37/edge-2/edge.json")
        in report
    )
    expected = read(d / "plan.json")["expect_status_auth_business"]
    for name, values in expected.items():
        i = shop.INDEX[name]
        assert values == [
            scene["requests"][i - 1]["status"],
            sum(r["id"] == i for r in read(d / "shop.json")["auth"]),
            sum(r["id"] == i for r in read(d / "shop.json")["orders"]),
        ]
    return {
        "product": "N" if adopt else "K",
        "operational": "hold",
        "release": builds,
        "times": times,
        "smoke": suites,
        "orders": prior,
        "shop": scene,
        "edge": edge,
        "perf": perf,
        "table": table(d),
        "grpc": rpc,
    }


if __name__ == "__main__":
    print(
        json.dumps(
            verify(Path(__file__).resolve().parent / "results/m37"),
            indent=2,
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        )
    )
