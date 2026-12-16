"""Replay the published M35 evidence offline. Does not start clients or servers."""

import json
import sys
from datetime import datetime
from hashlib import sha256
from pathlib import Path

import m35_features
import m35_first
import m35_hosts
import m35_run
import m35_score
from m35_hosts import read
from m35_hosts_mix import kind

HERE = Path(__file__).resolve().parent
ROOT = HERE / "results/m35"
sys.path.insert(0, str(HERE.parent / "examples/m35"))
import replay


def timing():
    p = read(ROOT / "plan.json")
    assert (
        p == m35_run.BUDGET
        and sum(p["caps_s"].values()) + p["reserve_s"] + p["external_s"]
        == p["total_s"]
        == 330
    )
    logs = sorted(
        (read(f) for f in ROOT.glob("*.wall.json")), key=lambda r: r["started_utc"]
    )
    assert [(r["phase"], r["attempt"], r["passed"]) for r in logs] == [
        ("first", 1, False),
        ("first", 2, False),
        ("first", 3, True),
        ("perf", 1, True),
        ("service", 1, True),
        ("demo", 1, True),
        ("hosts", 1, False),
        ("hosts", 2, True),
    ]
    total = 0
    elapsed = {}
    for r in logs:
        name = r["phase"]
        steps = r["steps"]
        assert [s["dry"] for s in steps] == [True, False] and steps[0]["code"] == 0
        assert (steps[1]["code"] == 0) == r["passed"] and not r["active"]
        assert abs(sum(s["seconds"] for s in steps) - r["elapsed_s"]) < 0.1
        assert 0 < r["elapsed_s"] <= p["caps_s"][name]
        assert abs(r["remaining_before_s"] + total - 325) < 0.001
        delta = datetime.fromisoformat(r["end_utc"]) - datetime.fromisoformat(
            r["started_utc"]
        )
        assert abs(delta.total_seconds() - r["elapsed_s"]) <= 1
        total += r["elapsed_s"]
        elapsed[name] = round(elapsed.get(name, 0) + r["elapsed_s"], 4)
    assert total <= 325
    return {
        "elapsed_s": elapsed,
        "attempts": len(logs),
        "including_reserve_s": round(total + 5, 4),
        "limit_s": 330,
    }


def practice():
    # Replay the rejected service window directly from the client clock.
    failed = ROOT / "hosts"
    bad = read(failed / "local-practice-002/client.json")
    start = bad["plan"]["start_ns"]
    assert bad["plan"]["case"] == "S" and bad["done_utc"] - start >= 3020000000
    old = read(failed / "dry.json")["inputs"]
    current = m35_hosts.inputs()
    assert [k for k, v in old.items() if current[k] != v] == ["m35_hosts_mix.py"]
    patch = (ROOT / "hosts-to-attempt1.patch").read_text()
    delta = "".join(
        line[1:] for line in patch.splitlines(keepends=True)[3:] if line.startswith("-")
    )
    worker = (HERE / "m35_hosts_mix.py").read_text()
    assert "socket.TCP_NODELAY" in delta and worker.count(delta) == 1
    assert (
        sha256(worker.replace(delta, "").encode()).hexdigest()
        == old["m35_hosts_mix.py"]
    )
    folder = ROOT / "hosts-2/hosts"
    h = m35_hosts.audit(folder)
    assert h["topology"] == "loopback" and [s["case"] for s in h["windows"]] == [
        "F",
        "S",
    ]
    f, shop = h["windows"]
    assert f["planned"] == 36000 and shop["ok"] + shop["expected_denied"] == 300
    post = {}
    for trial in (failed, folder):
        client = read(trial / "local-practice-002/client.json")
        values = [
            t2 - t1
            for i, _, t1, t2, status, ok in client["metrics"]["rows"]
            if kind(i) == "post" and status == 200 and ok
        ]
        assert len(values) == 15
        post["original" if trial == failed else "fixed"] = {
            "min_ns": min(values),
            "max_ns": max(values),
            "drain_ns": client["done"]["elapsed_ns"] - 3000000000,
        }
    assert post["fixed"]["drain_ns"] < 20000000 < post["original"]["drain_ns"]
    # A shared boot cannot be accepted as an independent client.
    fake = read(ROOT / "hosts.example.json")
    assert (
        not fake["approved"] and m35_hosts.campaign(fake)["topology"] == "not-approved"
    )
    fake["client"]["boot_sha256"] = fake["proxy"]["boot_sha256"]
    try:
        m35_hosts.campaign(fake)
    except ValueError:
        pass
    else:
        raise AssertionError("same kernel misclassified")
    return {
        "loopback": h,
        "connection_fix": post,
        "independent": "not-run",
        "fake_split": "rejected",
    }


def verify():
    time = timing()
    build = read(ROOT / "build.json")
    meta = read(ROOT / "perf.plan.json")["meta"]
    assert meta["builds"] == build["archives"]
    for k, v in meta["env"]["executable"].items():
        assert build["rebuilt"][k] == {**v, "path": meta["paths"][k]}
    first = ROOT / "first-3/first.json"
    for k in ("K", "lean"):
        assert (
            read(first.with_suffix(".plan.json"))["release_sha256"][k]
            == build["rebuilt"][k]["sha256"]
        )
    for k in "XK":
        assert build["original"][k]["sha256"] == meta["builds"][k]["original_sha256"]
    assert (
        read(ROOT / "first.json")["error"] == "AssertionError"
        and read(ROOT / "first-2/first.json")["error"] == "OSError"
    )
    p = m35_score.report(ROOT)
    assert m35_score.csv_text(p["samples"]) == (ROOT / "samples.csv").read_text()
    assert p["elapsed_s"] <= time["elapsed_s"]["perf"]
    fixed = [s for s in p["samples"] if s["case"] == "F"]
    p.update(
        fixed_pass=sum(r["slo"] for r in fixed),
        fixed_windows=len(fixed),
        mutations=m35_score.tampering(ROOT),
    )
    trials = {}
    for key in ("demo", "service"):
        path = ROOT / (key + ".json")
        d = read(path)
        assert d["binary"] == build["rebuilt"]["K"]["sha256"] and d["mixed"] == (
            key == "service"
        )
        assert d["elapsed"] < time["elapsed_s"][key]
        trials[key] = replay.audit(path)
    roles = practice()
    for sub in ("hosts", "hosts-2/hosts"):
        manifest = read(ROOT / sub / "actual.json")
        assert manifest["proxy"]["builds"]["K"] == build["rebuilt"]["K"]["sha256"]
        for role, name in (("origin", "rust"), ("client", "driver")):
            assert manifest[role]["sha256"] == build["rebuilt"][name]["sha256"]
    return {
        "schema": "kubio.m35.decision.1",
        "first": m35_first.audit(first),
        "inventory": m35_features.audit(),
        "timing": time,
        "perf": p,
        "roles": roles,
        "cutover": "held",
        **trials,
    }


if __name__ == "__main__":
    if not __debug__:
        sys.exit("requires assertions")
    print(
        json.dumps(
            verify(), ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2
        )
    )
