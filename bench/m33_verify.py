"""Replay sealed M33 server/peer/collector receipts. No running services or binaries needed."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from m33_build import BASE, ROOT, digest

DATA = ROOT / "bench/results/m33"
sys.path[:0] = [
    str(ROOT / "tests"),
    str(ROOT / "examples/m33"),
    str(ROOT / "examples/m33/monitor"),
]


def read(name):
    return json.loads((DATA / name).read_text())


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def inputs():
    b = read("build.json")
    tools = b["tools"]
    plan = read("manual/manual.plan.json")
    require(
        b["base"] == BASE and plan["cap_s"] == 30,
        "prior commit and manual plan",
    )
    require(
        b["versions"]["rustc"].startswith("rustc 1.100.1 ")
        and b["pebble"] == "v2.10.3",
        "tools",
    )
    old = read("../m32/build.json")
    for f in ["Cargo.toml", "Cargo.lock", "rust-toolchain.toml"]:
        require(b["inputs"][f] == old["inputs"][f], f)
    for f, v in b["inputs"].items():
        require(digest(ROOT / f) == v, f)
    x = tools["KUBIO"]["sha256"]
    require(
        x == tools["release"]["sha256"]
        and len({x, tools["KUBIO_LEAN"]["sha256"], tools["base"]["sha256"]}) == 3,
        "builds",
    )
    require(tools["base"]["sha256"] == old["tools"]["KUBIO"]["sha256"], "M32 binary")
    with tempfile.TemporaryDirectory() as d:
        target = Path(d) / "kubio-migrate"
        subprocess.run(
            [sys.executable, "-B", ROOT / "scripts/build_migrate.py", "--out", target],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        require(
            all(
                tools[k]["sha256"] == digest(target) == old["tools"]["zipapp"]["sha256"]
                for k in ["zipapp", "installed_cli", "base_cli"]
            ),
            "zipapp",
        )
    for name in ["orders", "auto", "monitor-2", "pressure"]:
        spec = read(f"{name}/{name.split('-')[0]}.plan.json")
        for k, v in spec["tools"].items():
            require(
                v
                == tools["CHALLTESTSRV" if k in ("challtestsrv", "dns") else k.upper()],
                name + " " + k,
            )
        if name != "auto":
            files = spec["files"].copy()
        else:
            files = {"tests/" + f: h for f, h in spec["sources"].items()}
        for f, v in files.items():
            require(b["inputs"][f] == v, f)
    require(
        x
        == read("manual/manual.plan.json")["kubio_sha256"]
        == read("admin/admin.plan.json")["X"],
        "markers",
    )
    return x


def first_attempt():
    """Recover just the earlier probe. No server, alert condition or collector changed."""
    earlier = read("monitor/monitor.plan.json")
    final = read("monitor-2/monitor.plan.json")
    for key in ("contracts", "tools", "basis", "cap_s"):
        require(earlier[key] == final[key], key)
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "trial.py"
        src.write_bytes((ROOT / "examples/m33/monitor/trial.py").read_bytes())
        subprocess.run(
            ["patch", "-R", "--batch", "-i", DATA / "monitor/to-final.patch", src],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        for f, h in earlier["files"].items():
            require(digest(src if f.endswith("/trial.py") else ROOT / f) == h, f)
    return read("monitor/time.json")["error"]


def timing(x):
    from m33_run import PHASES

    phases = {}
    for path in sorted(DATA.glob("*/time.json")):
        name = path.parent.name
        t = read(path)
        phase = name.split("-")[0]
        require(
            t["phase"] == phase
            and t["kubio"] == x
            and 0 < t["elapsed_s"] <= t["limit_s"] <= PHASES[phase][1] + 2,
            name,
        )
        spec = read(f"{name}/{phase}.plan.json")
        require(0 < spec["cap_s"] <= t["limit_s"], "dry-run cap")
        if name == "regression":
            order = [
                "integration",
                "lean-integration",
                "tls",
                "quic",
                "reload",
                "proxy",
                "grpc",
            ]
            require(
                t["ok"]
                and t["completed"] == ["dry-run", *order]
                and set(spec["commands"]) == set(order),
                name,
            )
        elif name == "monitor":
            require(
                not t["ok"]
                and t["completed"] == ["dry-run"]
                and "trial.py" in t["error"],
                "retain failure",
            )
        else:
            require(t["ok"] and t["completed"] == ["dry-run", phase], name)
        phases[name] = t["elapsed_s"]
    require(set(phases) == set(PHASES) | {"monitor-2"}, "phase set")
    spent = round(sum(phases.values()), 3)
    require(spent + 5 <= 330, "330 seconds")
    return {
        "elapsed_s": phases,
        "sum_s": spent,
        "reserve_s": 5,
        "charged_s": round(spent + 5, 3),
        "initial_failure": first_attempt(),
    }


def evaluate():
    import m31_admin
    import m32_order_audit
    import m33_auto_audit
    import m33_pressure
    import manual_audit
    import trial

    x = inputs()
    replay = m33_auto_audit.replay(DATA.parent / "m32/auto/auto.json")
    require(
        replay == read("replay.json") and replay["evaluated"] == 20,
        "historical episodes",
    )
    manual = manual_audit.audit(DATA / "manual/manual.json")
    orders = m32_order_audit.audit(DATA / "orders/orders.json")
    auto = m33_auto_audit.audit(DATA / "auto/auto.json")
    admin = m31_admin.audit(DATA / "admin/admin.json")
    monitor = trial.audit(DATA / "monitor-2/monitor.json")
    measured = read("monitor-2/monitor.json")
    monitor.update(
        first_scrape_ms=measured["first_scrape_seen_ms"],
        first_alert_ms=measured["frames"]["one"]["observed_ms"],
    )
    require(
        0
        < monitor["first_scrape_ms"]
        <= monitor["first_alert_ms"]
        <= measured["duration"] * 1000,
        "discovery",
    )
    checks = (manual, auto, monitor)
    cases = [case for test in checks for case in test["passed"]]
    require(
        len(cases) == len(set(cases)) == 49 and len(orders["contracts"]) == 9,
        "distinct cases",
    )
    mutations = sum(len(t["mutations"]) for t in checks)
    require(mutations == 17 and len(orders["mutations"]) == 9, "negative controls")
    return {
        "sha256": x,
        "live_contracts": len(cases),
        "mutations": mutations,
        "m32_replay": replay["evaluated"],
        "manual": manual,
        "auto": auto,
        "monitor": monitor,
        "orders": orders,
        "pressure": m33_pressure.audit(DATA / "pressure/pressure.json"),
        "admin": admin,
        "time": timing(x),
        "decision": {
            "server": "adopt",
            "cert_status": "adopt",
            "monitor": "optional loopback collector and local evaluation; no external delivery tested",
            "production": "hold for independent hosts",
        },
    }


if __name__ == "__main__":
    print(json.dumps(evaluate(), sort_keys=True, indent=2))
