"""M37 isolated HTTP/1 comparison and matched XFF diagnostic. No remote targets."""

import argparse
import json
import os
import platform
import signal
import socket
import subprocess
import tempfile
import time
from http.client import HTTPConnection
from pathlib import Path

import m36_perf as base
from experiment import checkpoint, digest, exclusive, stamp
from m8 import expire, work
from m8_report import require
from m8_server import DATA, HOST, IP, ports, process
from m11 import observed
from m11_cpu import topology
from m14 import origin_for
from m20 import fingerprint, persist
from m20_sample import configure, identity, normalized
from m35_perf import HERE, build, job
from m36_memory import snapshot

LIMIT = 165
INPUTS = [*base.INPUTS, "m37_perf.py"]
CLIENT = "192.0.2.42"
POLICY = f"""allow_cidrs = ["{CLIENT}/32"]
rate_limit = "probe"
[site.client_ip]
trusted_proxies = ["127.0.0.1/32"]
require_proxy = true
[site.rate_limit.probe]
requests = 1000000
period_ms = 1000
burst = 4096
max_clients = 32
"""


def driver():
    """Compile an isolated M22 driver copy with one fixed field for both H arms."""
    path = work() / "m37load"
    require(not path.exists(), "use a fresh feature driver")
    with tempfile.TemporaryDirectory(dir=work()) as tmp:
        src = Path(tmp) / "main.go"
        src.write_bytes((HERE / "m10load/main.go").read_bytes())
        for name in (
            "m12load",
            "m13load",
            "m13_dist",
            "m17load",
            "m19load",
            "m20load",
            "m22load",
        ):
            subprocess.run(
                [
                    "git",
                    "apply",
                    "--no-index",
                    "--include=main.go",
                    HERE / (name + ".patch"),
                ],
                cwd=tmp,
                check=True,
            )
        text = src.read_text()
        placeholder = "req.Host = host"
        require(text.count(placeholder) == 1, "driver drift")
        src.write_text(
            text.replace(
                placeholder,
                placeholder + f'\n\treq.Header.Set("X-Forwarded-For", "{CLIENT}")',
            )
        )
        env = dict(os.environ, GOPROXY="off", GOTOOLCHAIN="local")
        subprocess.run(
            ["go", "build", "-trimpath", "-o", path, "main.go"],
            cwd=tmp,
            env=env,
            check=True,
        )
    print("m37load", digest(path))


def plan():
    cfg = base.plan()
    cfg["jobs"] = [
        dict(j, arm="N0" if j["arm"] == "B" else j["arm"])
        for j in cfg["jobs"]
        if j["group"] in ("main", "repeat")
    ] + [
        job("feature", "H", a, block, pos)
        for block, order in enumerate((("N0", "N1"), ("N1", "N0")), 1)
        for pos, a in enumerate(order, 1)
    ]
    cfg["gates"] = [
        "stop at >=3/4 pairs CPU/ok >+5% or RPS <-5%; review and hold unexplained PSS >+5% in >=3/4",
        "hold at >=2/4 p99 >2x, W RPS down 4/4, F E p99 >10ms or failures+missed>36",
        "separate K/K noise and N0/N1 feature; require approved H only and full N1 count",
    ]
    cfg["feature"] = {
        "header": "X-Forwarded-For",
        "value": CLIENT,
        "check": "GET /api?parity",
        "driver": "xff",
    }
    return cfg


def prepare():
    require(
        not os.environ.keys() & {"M22_LEDGER", "RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS"},
        "unexpected override",
    )
    root = work()
    bins = {a: root / a[0] / "target/release/kubio" for a in ("K", "N0", "N1")}
    bins.update(
        driver=root / "m22load",
        xff=root / "m37load",
        rust=root / "origin20-target/release/rust-origin",
    )
    layout = topology()
    base.hide_lineage(layout["cgroup"])
    k = build(root, "K")
    folder = root / "N"
    keys = ["Cargo.toml", "Cargo.lock", "rust-toolchain.toml"]
    candidates = [
        *keys,
        *(str(p.relative_to(folder)) for p in sorted((folder / "src").rglob("*.rs"))),
    ]
    n = {name: digest(folder / name) for name in candidates}
    require(
        n != k["inputs"]
        and all(n[name] == k["inputs"][name] for name in keys)
        and "access_log: false" in (folder / "src/config.rs").read_text(),
        "N source",
    )
    prev = json.loads((HERE / "results/m36/perf.plan.json").read_bytes())["meta"]
    require(base.clean(k) == prev["builds"]["K"], "K source")
    exe = {
        a: {"sha256": digest(path), "bytes": path.stat().st_size}
        for a, path in bins.items()
    }
    require(
        exe["K"] == prev["env"]["executable"]["K"]
        and len({v["sha256"] for v in exe.values()}) == len(bins) - 1
        and all(p.resolve() == p for p in bins.values()),
        "release identities",
    )
    certs = root / "m8-certs"
    require((certs / "leaf.key").is_file(), "test key")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        wd = Path(tmp)
        _, files = configure("K", wd, 18080, 18443, 19000, certs, bins["K"])
        template = normalized(files, wd, 18080, 18443, 19000)
    require(base.clean(template) == prev["templates"]["K"], "M36 input")
    versions = {
        k: subprocess.check_output(v, text=True).strip()
        for k, v in {
            "rust": ["rustc", "-Vv"],
            "cargo": ["cargo", "-V"],
            "go": ["go", "version"],
        }.items()
    }
    require(versions["rust"].startswith("rustc 1.100.1 "), "compiler")
    meta = {
        "env": {
            "versions": versions,
            "kernel": platform.platform(),
            "boot_hash": digest("/proc/sys/kernel/random/boot_id"),
            "executable": exe,
            "inputs": {name: digest(HERE / name) for name in INPUTS},
        },
        "layout": layout,
        "builds": {
            "K": k,
            "N": {
                "source": str(folder),
                "inputs": n,
                "release_flags": k["release_flags"],
                "features": k["features"],
                "access_log": False,
            },
        },
        "paths": {a: str(p) for a, p in bins.items()},
        "templates": {
            "K": template,
            "N0": template,
            "N1": {"kubio.toml": template["kubio.toml"] + POLICY},
        },
        "test_certs": {name: digest(certs / name) for name in ("ca.pem", "leaf.pem")},
    }
    return {"schema": "m37-perf/1", "cfg": plan(), "meta": meta}, bins


def policy_status(folder):
    """Only numerical policy fields, after scoring and the idle sample."""
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(1)
        conn.connect(str(folder / ".kubio/kubio.toml.sock"))
        conn.sendall(b"status\n")
        with conn.makefile("rb") as reply:
            require(reply.readline() == b"OK\n", "status")
            return json.loads(reply.read()).get("client_policies", [])


def feature_trial(folder, row, cfg, bins, meta):
    """Keep M36 acquisition intact. Add a separate receipt and a post-drain status read."""
    layout = meta["layout"]
    arm = row["job"]["arm"]
    exe = bins[arm]
    row["other_copies"] = base.peers(exe)
    with origin_for(folder, row, bins, layout) as (backend, origin):
        row["origin"].update(identity(backend.pid, bins["rust"]))
        http, https = ports(2)
        cmd, files = configure(
            "K", folder, http, https, origin, work() / "m8-certs", exe
        )
        if arm == "N1":
            files["kubio.toml"] += POLICY
            (folder / "kubio.toml").write_text(files["kubio.toml"])
        require(
            normalized(files, folder, http, https, origin) == meta["templates"][arm],
            "config drift",
        )
        row.update(
            http=http,
            https=https,
            command=cmd,
            files=files,
            folder=str(folder),
            target=http,
        )
        row["launch_ns"] = time.monotonic_ns()
        with process(cmd, folder, layout["product"], True) as proxy:
            deadline = time.monotonic() + 3
            while True:
                try:
                    with socket.create_connection((IP, http), timeout=0.25):
                        break
                except ConnectionRefusedError:
                    require(
                        proxy.poll() is None and time.monotonic() < deadline, "listener"
                    )
                    time.sleep(0.001)
            row["listening_ns"] = time.monotonic_ns()
            row["server"] = {
                **identity(proxy.pid, exe),
                "info": observed(proxy.pid, layout["product"]),
            }
            row["bound"] = snapshot(proxy.pid, "listening")
            row["request_ns"] = time.monotonic_ns()
            con = HTTPConnection(IP, http, timeout=1)
            try:
                con.request(
                    "GET",
                    "/api?parity",
                    headers={"Host": HOST, "X-Forwarded-For": CLIENT},
                )
                resp = con.getresponse()
                require((resp.status, resp.read()) == (200, DATA), "feature smoke")
            finally:
                con.close()
            row["success_ns"] = time.monotonic_ns()
            row["first"] = s = snapshot(proxy.pid, "first")
            row["idle"] = {
                "pss_kib": s["pss"],
                "rss_kib": s["rss"],
                "fds": s["fd"],
                "memory_kib": (s["cgroup"]["current"] + 1023) // 1024,
            }
            base.measure(folder, row, cfg, bins["xff"], proxy, backend, origin, layout)
            time.sleep(cfg["stop_client_idle_ms"] / 1000)
            row["quiet"] = snapshot(proxy.pid, "idle")
            row["copies_at_exit"] = base.peers(exe)
            row["policy"] = policy_status(folder)
        row["exit"] = proxy.returncode
    pids = sorted(
        pid
        for role in ("servers", "client", "origin")
        for pid in row["resources"][role][0]["members"]
    )
    require(all(not Path(f"/proc/{p}").exists() for p in pids), "child not reaped")
    row["reaped"] = pids


def once(out, index, row, spec, bins):
    if row["job"]["group"] != "feature":
        return base.once(out, index, row, spec, bins)
    with tempfile.TemporaryDirectory(dir=work(), prefix="p37.") as tmp:
        feature_trial(Path(tmp), row, spec["cfg"], bins, spec["meta"])
    row["elapsed_s"] = time.monotonic() - row.pop("start_mono")
    saved = base.clean(row)
    saved["digest"] = fingerprint(saved)
    return saved


def run(out, dry):
    start = time.monotonic()
    require(
        out.name == "perf.json"
        and not out.exists()
        and not list(out.parent.glob("perf-*.bin.gz")),
        "use fresh perf.json",
    )
    spec, bins = prepare()
    data = base.clean(spec)
    seal = out.with_suffix(".plan.json")
    if dry:
        require(not seal.exists(), "new plan required")
        checkpoint(seal, data)
        print("M37 32 x (1+3s), including overhead", plan()["estimate_s"], "/ 165s")
        return
    require(json.loads(seal.read_bytes()) == data, "dry-run seal changed")
    old = signal.signal(signal.SIGALRM, expire)
    data.update(complete=False, rows=[], started_utc=stamp())
    try:
        signal.setitimer(
            signal.ITIMER_REAL, max(0.001, LIMIT - 7 - (time.monotonic() - start))
        )
        for index, j in enumerate(spec["cfg"]["jobs"], 1):
            now = time.monotonic()
            require(now - start + (33 - index) * 4.55 < LIMIT - 7, "L2 time")
            row = {
                "job": j,
                "start_s": now - start,
                "start_mono": now,
                "started_utc": stamp(),
                "load": os.getloadavg(),
            }
            result = once(out, index, row, spec, bins)
            data["rows"].append(result)
            persist(out, data)
            m = result["metrics"]
            print(
                index,
                j["group"],
                j["case"],
                j["arm"],
                m["ok"],
                m["errors"],
                m["missed"],
                m["p99_ms"],
                flush=True,
            )
        data["complete"] = True
    except BaseException as exc:
        data["interrupted"] = type(exc).__name__
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        data.update(elapsed_s=time.monotonic() - start, end_utc=stamp())
        persist(out, data)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path, nargs="?")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--build-driver", action="store_true")
    args = p.parse_args()
    if args.build_driver:
        if args.output or args.dry_run:
            p.error("--build-driver is a separate offline step")
        driver()
    elif args.output:
        with exclusive():
            run(args.output.resolve(), args.dry_run)
    else:
        p.error("missing perf.json or --build-driver")
