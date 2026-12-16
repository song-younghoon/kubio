"""Offline cross-checks. No server, CA, private key or replay of a live request."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from m34_build import BASE, ROOT, digest
from m34_run import PHASES

DATA = ROOT / "bench/results/m34"
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]


def read(name):
    return json.loads((DATA / name).read_text())


def require(ok, why):
    if not ok:
        raise ValueError(why)


def baseline():
    """Previous counts constrain the exercise. They do not identify a missed host."""
    old = DATA.parent / "m33"
    for row in (old / "SHA256SUMS").read_text().splitlines():
        value, file = row.split("  ", 1)
        if file.startswith("bench/results/m33/"):
            require(digest(ROOT / file) == value, file)
    mon = read("../m33/monitor-2/monitor.json")
    before, after = [mon["frames"][key] for key in ("normal", "gap")]
    require(
        before["risk"] == after["risk"]
        and not before["alerts"]
        and not after["alerts"],
        "prior current",
    )
    pressure = read("../m33/pressure/pressure.json")
    late = read("../m33/auto/auto.json")["late"]
    start = late["events"]["start"]["clients"][0]
    fresh = late["events"]["recovered"]["clients"][0]
    publish = next(
        e["at_ms"]
        for e in late["log"]
        if e.get("phase") == "publish" and e["version"] == 2
    )
    deliveries = read("../m33/orders/orders.json")["auto"]["orders"]
    require(
        [r["id"] for r in deliveries] == [1, *range(3, 11)]
        and sum(r["method"] == "POST" for r in deliveries) == 8,
        "prior orders",
    )
    historical = {
        "collector_short_ms": mon["between"][1]["at_ms"] - mon["between"][0]["at_ms"],
        "critical_total": [before["critical_total"], after["critical_total"]],
        "pressure_lag_seconds": pressure["blocked"]["observer_lag_seconds"],
        "certificate_log_drops": pressure["blocked"]["event_drops_total"],
        "late_publish_after_expiry_ms": publish - start["not_after"] * 1000,
        "new_handshake_after_publish_ms": fresh["handshake_utc_ms"] - publish,
        "derive_names_or_lost_events": False,
    }
    require(historical == read("plan.json")["historical"], "baseline mismatch")
    return historical


def inputs():
    b = read("build.json")
    tools = b["tools"]
    old = read("../m33/build.json")
    require(
        b["base"] == BASE == read("plan.json")["base"]
        and b["versions"]["rustc"].startswith("rustc 1.100.1 "),
        "baseline",
    )
    for path, h in b["inputs"].items():
        require(digest(ROOT / path) == h, path)
    for key in ("Cargo.lock", "Cargo.toml", "rust-toolchain.toml"):
        require(b["inputs"][key] == old["inputs"][key], key)
    exe = tools["KUBIO"]["sha256"]
    require(
        exe == tools["release"]["sha256"]
        and tools["base"]["sha256"] == old["tools"]["KUBIO"]["sha256"]
        and len({exe, tools["base"]["sha256"], tools["KUBIO_LEAN"]["sha256"]}) == 3,
        "product",
    )
    with tempfile.TemporaryDirectory() as work:
        output = Path(work) / "kubio-migrate"
        subprocess.run(
            [sys.executable, "-B", ROOT / "scripts/build_migrate.py", "--out", output],
            stdout=subprocess.DEVNULL,
            check=True,
        )
        require(
            all(
                tools[k]["sha256"] == digest(output) == old["tools"]["zipapp"]["sha256"]
                for k in ("zipapp", "installed_cli", "base_cli")
            ),
            "migrate",
        )
    return exe, b


def timing(exe, build):
    limits = read("plan.json")["limits"]
    elapsed = {}
    for file in sorted(DATA.glob("*/time.json")):
        name = file.parent.name
        kind = name.split("-")[0]
        spec = read(f"{name}/{kind}.plan.json")
        data = read(f"{name}/time.json")
        lean = kind == "lean"
        cap = 20 if lean else min(PHASES[kind][1], limits["allocated_s"][kind])
        require(
            data["kubio"] == (build["tools"]["KUBIO_LEAN"]["sha256"] if lean else exe)
            and data["phase"] == kind
            and 0 < data["elapsed_s"] <= data["limit_s"] <= cap
            and 0 < spec["cap_s"] <= data["limit_s"],
            name + " time",
        )
        elapsed[name] = data["elapsed_s"]
        for k, v in spec.get("tools", {}).items():
            key = "CHALLTESTSRV" if k in ("challtestsrv", "dns") else k.upper()
            require(build["tools"][key] == v, name + " " + k)
        for f, h in spec.get("sources", spec.get("files", {})).items():
            require(build["inputs"][("tests/" if kind == "auto" else "") + f] == h, f)
        if kind in ("manual", "cli"):
            require(
                exe == spec.get("kubio_sha256", spec.get("kubio")), name + " executable"
            )
        if name == "auto":
            require(
                not data["ok"]
                and data["completed"] == ["dry-run"]
                and "m33_auto_audit.py" in data["error"],
                "first attempt",
            )
        else:
            labels = [name.split("-")[0]]
            if kind == "regression":
                labels = [
                    "integration",
                    "lean-integration",
                    "tls",
                    "quic",
                    "reload",
                    "proxy",
                    "grpc",
                ]
                require(set(spec["commands"]) == set(labels), "integration")
            require(
                data["ok"] and data["completed"] == ["dry-run", *labels],
                name + " completion",
            )
    require(
        set(elapsed) == set(PHASES) | {"auto-2", "lean"}
        and elapsed["auto-2"] <= 75
        and elapsed["manual"] + elapsed["lean"] <= 50,
        "all attempts",
    )
    total = round(sum(elapsed.values()), 3)
    require(total <= 325, "internal cap")
    return {
        "seconds": elapsed,
        "total": total,
        "reserve": 5,
        "charged": round(total + 5, 3),
    }


def main():
    if not __debug__:
        raise ValueError("enable assertions")
    import m34_auto
    import m34_cli
    import m34_lean
    import m34_orders

    from examples.m34 import demo
    from examples.m34.monitor import trial

    exe, b = inputs()
    old = baseline()
    times = timing(exe, b)
    require(
        read("auto/auto.plan.json") == read("auto-2/auto.plan.json"), "changed criteria"
    )
    first = read("auto/auto.json")
    require(
        first["disk"]["error"] == "deadline challenge"
        and "writing" not in first["disk"]["events"]
        and first["disk"]["log"][-1]["phase"] == "publish",
        "unreached injection",
    )
    first_ok = {}
    for lane in ("early", "late"):
        m34_auto.oracle.verify(lane, first[lane])
        first_ok[lane] = m34_auto.history(lane, first[lane])
    manual = demo.audit(DATA / "manual/manual.json")
    auto = m34_auto.audit(DATA / "auto-2/auto.json")
    orders = m34_orders.audit(DATA / "orders/orders.json")
    monitor = trial.audit(DATA / "monitor/monitor.json")
    cli = m34_cli.audit(DATA / "cli/cli.json")
    require(
        [len(item["passed"]) for item in (manual, auto, orders, monitor)]
        == [17, 24, 3, 7]
        and len(orders["contracts"]) == 9
        and len(cli) == 15,
        "contracts",
    )
    mutations = (
        sum(len(item["mutations"]) for item in (manual, auto, orders))
        + monitor["mutations"]
    )
    require(mutations == 35, "negative controls")
    result = {
        "sha256": exe,
        "prior": old,
        "time": times,
        "initial": {"disk": "deadline challenge", "completed": first_ok},
        "manual": manual,
        "auto": auto,
        "orders": orders,
        "monitor": monitor,
        "cli": cli,
        "mutations": mutations,
        "lean": m34_lean.audit(
            DATA / "lean/lean.json", b["tools"]["KUBIO_LEAN"]["sha256"]
        ),
        "scope": {
            "server": "bounded process memory",
            "cli": "owner socket",
            "monitor": "local optional",
            "cutover": "held for independent latency and throughput checks",
        },
    }
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
