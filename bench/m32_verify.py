"""Replay sealed M32 TLS/CA/peer receipts. No running services or binaries needed."""

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from m32_build import BASE, ROOT, digest

DATA = ROOT / "bench/results/m32"
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "examples/m32")]


def read(name):
    return json.loads((DATA / name).read_text())


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def inputs():
    b = read("build.json")
    tools = b["tools"]
    plan = read("plan.json")
    require(
        b["base"] == plan["base"] == BASE and plan["cap_s"] == 330,
        "prior commit and budget",
    )
    require(
        b["versions"]["rustc"].startswith("rustc 1.100.1 ")
        and b["pebble"] == "v2.10.3",
        "tools",
    )
    old = read("../m31/build.json")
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
    require(tools["base"]["sha256"] == old["sha256"]["X"], "M31 binary")
    with tempfile.TemporaryDirectory() as d:
        target = Path(d) / "kubio-migrate"
        subprocess.run(
            [sys.executable, "-B", ROOT / "scripts/build_migrate.py", "--out", target],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        require(
            all(
                tools[k]["sha256"] == digest(target) == old["sha256"]["cli"]
                for k in ["zipapp", "installed_cli", "base_cli"]
            ),
            "zipapp",
        )
    for name in ["orders", "auto"]:
        spec = read(f"{name}/{name}.plan.json")
        for k, v in spec["tools"].items():
            require(
                v
                == tools["CHALLTESTSRV" if k in ("challtestsrv", "dns") else k.upper()],
                name + " " + k,
            )
        if name == "orders":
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


def guard():
    # Recreate the exact earlier verifier and its measured inputs in isolation.
    previous = read("guard/build.json")["inputs"]
    with tempfile.TemporaryDirectory() as d:
        replay = Path(d)
        for f in [*previous, "scripts/kubio-migrate", "bench/results/m31/build.json"]:
            (replay / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / f, replay / f)
        shutil.copytree(DATA / "guard", replay / "bench/results/m32")
        subprocess.run(
            ["patch", "--batch", "-R", "-p1", "-i", DATA / "guard/to-final.patch"],
            cwd=replay,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        for f, v in previous.items():
            require(digest(replay / f) == v, "guard " + f)
        verdict = subprocess.check_output(
            [sys.executable, "-B", "bench/m32_verify.py"], cwd=replay
        )
        require(
            verdict == (DATA / "guard/decision.json").read_bytes(), "guard decision"
        )
        return json.loads(verdict)


def timing(x, previous):
    phases = {}
    for path in sorted(DATA.glob("*/time.json")):
        name = path.parent.name
        t = read(path)
        require(
            t["phase"] == name.split("-")[0]
            and t["kubio"] == x
            and 0 < t["elapsed_s"] <= t["limit_s"],
            name,
        )
        if name == "regression":
            order = [
                "integration",
                "lean-integration",
                "tls",
                "quic",
                "reload",
                "proxy",
                "grpc",
                "go",
                "go10",
            ]
            require(t["ok"] and t["completed"] == ["dry-run", *order], "regression")
            require(
                set(read("regression/regression.plan.json")["commands"]) == set(order),
                "regression plan",
            )
        else:
            require(t["ok"] and t["completed"] == ["dry-run", t["phase"]], name)
        phases[name] = t["elapsed_s"]
    require(
        set(phases) == {"manual", "orders", "auto", "admin", "regression"},
        "phases",
    )
    plan = read("final-plan.json")
    earlier = previous["time"]["sum_s"]
    require(
        earlier == plan["already_measured_s"]
        and plan["cap_s"] == 330
        and plan["outer_reserve_s"] == 5
        and set(phases) == set(plan["run"]),
        "final budget",
    )
    spent = round(sum(phases.values()) + earlier, 3)
    require(spent + 5 <= 330, "time")
    return {
        "elapsed_s": phases,
        "guard_s": earlier,
        "sum_s": spent,
        "reserve_s": 5,
        "charged_s": round(spent + 5, 3),
    }


def evaluate():
    import m31_admin
    import m32_auto_audit
    import m32_order_audit
    import manual_audit

    x = inputs()
    manual = manual_audit.audit(DATA / "manual/manual.json")
    previous = guard()
    orders = m32_order_audit.audit(DATA / "orders/orders.json")
    auto = m32_auto_audit.audit(DATA / "auto/auto.json")
    admin = m31_admin.audit(DATA / "admin/admin.json")
    cases = sorted([*manual_audit.CONTRACTS, *auto["passed"], *orders["contracts"]])
    require(
        len(cases) == len(set(cases)) == 46 and manual["contracts"] == 21,
        "distinct contracts",
    )
    mutations = sum(len(v["mutations"]) for v in (manual, orders, auto))
    require(mutations == 22, "mutations")
    return {
        "sha256": x,
        "contracts": cases,
        "count": len(cases),
        "mutations": mutations,
        "manual": manual,
        "orders": orders,
        "guard": {
            "sha256": previous["sha256"],
            "counted": False,
            "initial_run": previous["preview"],
        },
        "auto": auto,
        "admin": admin,
        "time": timing(x, previous),
        "decision": {
            "manual": "adopt",
            "automatic": "adopt within tested lifetime and authority scopes",
            "production": "hold for independent hosts",
        },
    }


if __name__ == "__main__":
    print(json.dumps(evaluate(), sort_keys=True, indent=2))
