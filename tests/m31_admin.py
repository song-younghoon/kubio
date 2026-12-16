"""Bounded local control-plane checks for explicit failure windows. No user input."""

import argparse
import json
import os
import socket
import tempfile
from pathlib import Path

from m27_reference import IP, command, process, require, sha, stage

import tls

BAD = {
    "zero": "fail_duration_ms=0",
    "negative": "fail_duration_ms=-1",
    "overflow": "fail_duration_ms=18446744073709551616",
    "type": "fail_duration_ms='2s'",
    "duplicate": "fail_duration_ms=1\nfail_duration_ms=1",
    "legacy": "fail_duration_ms=250\nfail_timeout_ms=5000",
    "threshold": "max_fails=0\nfail_duration_ms=1",
    "status": "fail_duration_ms=1000\nunhealthy_status=['1xx']",
    "latency": "fail_duration_ms=1000\nunhealthy_latency_ms=0",
    "missing": "unhealthy_status=['503']",
}


def plan(exe):
    return {
        "cap_s": 8,
        "estimate_s": 3,
        "source": sha(Path(__file__)),
        "X": sha(exe),
        "rejected": BAD,
        "claims": [
            "first refused dial counts once",
            "local no-healthy 503 adds nothing",
            "invalid check and reload preserve old generation",
            "renamed pool has no old history",
            "no private labels",
        ],
    }


def run(root, exe, data):
    port, closed = tls.ports(2)
    cfg = root / "admin.toml"

    def put(policy, name="app"):
        cfg.write_text(f"""[server]
http_listen="{IP}:{port}"
[upstream.{name}]
targets=["http://{IP}:{closed}"]
passive_health=false
{policy}
[[site]]
host="loop.test"
tls="off"
[[site.route]]
upstream="{name}"
""")
        data["inputs"].append(sha(cfg))

    def invoke(op, ok=True):
        return command(root, exe, op, "-c", cfg, ok=ok)

    def observe():
        d = json.loads(invoke("status").stdout)
        data["samples"].append(
            {
                k: d[k]
                for k in [
                    "passive_policies",
                    "generation",
                    "targets",
                    "passive_transport_total",
                    "passive_status_total",
                    "health_down_total",
                    "attempts_total",
                    "reload_failure_total",
                ]
            }
        )

    valid = "fail_duration_ms=30000\nunhealthy_status=['503']"
    put(valid)
    invoke("check")
    with process(root, [exe, "run", "-c", cfg], data, []):

        def probe():
            with socket.create_connection((IP, port), timeout=1) as sock:
                sock.sendall(
                    b"GET / HTTP/1.1\r\nHost: loop.test\r\nConnection: close\r\n\r\n"
                )
                with sock.makefile("rb") as f:
                    line = f.readline()
                    require(line.startswith(b"HTTP/1.1 "), "reply")
                    f.read()
                    return int(line.split()[1])

        data["statuses"] = [tls.wait_for(probe, 2), probe()]
        observe()
        raw = invoke("metrics").stdout.decode().splitlines()
        data["series"] = {}
        for line in raw:
            if line.startswith(
                (
                    "kubio_target_passive_",
                    "kubio_target_active_up",
                    "kubio_target_healthy",
                )
            ):
                name, value = line.split()
                require(name.endswith('{pool="0",target="0"}'), "fixed labels")
                data["series"][name.split("{")[0]] = int(value)
        for key, invalid in BAD.items():
            put(invalid)
            data["invalid"][key] = [
                invoke(op, False).returncode for op in ("check", "reload")
            ]
        observe()
        put(valid, "replacement")
        invoke("reload")
        observe()


def audit(path):
    spec = path.with_suffix(".plan.json")
    d = json.loads(path.read_text())
    require(
        d["seal"] == sha(spec)
        and json.loads(spec.read_text())["rejected"] == BAD
        and not d["exit"]
        and not d["log_secret_hits"],
        "seal",
    )
    require(
        d["statuses"] == [502, 503]
        and len(d["inputs"]) == len(BAD) + 2
        and set(d["invalid"]) == BAD.keys()
        and all(a and b for a, b in d["invalid"].values()),
        "invalids",
    )
    before, after, renamed = d["samples"]
    for r in [before, after, renamed]:
        require(
            r["attempts_total"]
            == r["health_down_total"]
            == r["passive_transport_total"]
            == 1
            and r["passive_status_total"] == 0,
            "no second dial or double count",
        )
    require(
        before["generation"] == after["generation"] == 1
        and renamed["generation"] == 2
        and before["targets"] == after["targets"] == [[False]]
        and renamed["targets"] == [[True]]
        and after["reload_failure_total"] == len(BAD),
        "generation",
    )
    metrics = d["series"].copy()
    left = metrics.pop("kubio_target_passive_remaining_ms")
    require(
        0 < left <= 30000
        and metrics
        == {
            "kubio_target_healthy": 0,
            "kubio_target_passive_failures": 1,
            "kubio_target_passive_max_fails": 1,
            "kubio_target_passive_excluded": 1,
            "kubio_target_active_up": 1,
        },
        "metrics",
    )
    return {
        "invalid_pairs": len(BAD),
        "fixed_label_series": len(metrics) + 1,
        "renamed": True,
        "attempts": 1,
        "statuses": d["statuses"],
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for name in ["kubio", "output", "audit"]:
        p.add_argument("--" + name, type=Path)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    os.umask(0o077)
    if a.audit:
        print(json.dumps(audit(a.audit)))
    else:
        out = a.output
        spec = out.with_suffix(".plan.json")
        if a.dry_run:
            stage(spec, json.dumps(plan(a.kubio), indent=2) + "\n")
        else:
            require(
                not out.exists() and json.loads(spec.read_text()) == plan(a.kubio),
                "dry run",
            )
            record = {"seal": sha(spec), "inputs": [], "samples": [], "invalid": {}}
            try:
                with tempfile.TemporaryDirectory() as d:
                    run(Path(d), a.kubio, record)
            finally:
                stage(out, json.dumps(record, indent=2) + "\n")
            print(json.dumps(audit(out)))
