"""Preflight. M29 named upstream native control vs Caddy 2.11.9."""

import argparse
import json
import os
import tempfile
from collections import Counter
from pathlib import Path

import lab
from lab import HOST, IP, ref, require, tls

STEPS = [["healthy", ""], ["exclude-B", "B"], ["return", ""]]


def plan(exe):
    return {
        "schema": "m30-preflight-1",
        "cap_s": 12,
        "estimate_s": {"setup": 2, "probes": 3, "cleanup": 1},
        "tools": {
            n: {"path": str(p), "sha256": ref.sha(p)}
            for n, p in (("kubio", exe), ("caddy", ref.CADDY))
        },
        "sources": {
            p.name: ref.sha(p)
            for p in (
                Path(__file__),
                Path(lab.__file__),
                lab.TEMPLATE,
                Path(ref.__file__),
                Path(tls.__file__),
            )
        },
        "steps": STEPS,
        "post_per_step": 12,
        "probe_evidence": "wait for EOF for A/B/C in new condition, Kubio status, then actual serial receipts",
        "expect": "Caddy RR even, native M29 bias C:A = 2:1 when B down. All approved exactly one auth GET and one POST. Stop on credential, identity or destination mismatch.",
    }


def native(p):
    return f"""[server]
http_listen="{IP}:{p["HTTP"]}"
https_listen="{IP}:{p["TLS"]}"

[upstream.orders]
targets={json.dumps([f"http://{IP}:{p[o]}" for o in "ABC"])}
balance="round_robin"
health_path="/ready"
health_interval_ms=250
health_timeout_ms=100
health_headers={{ X-Probe="kubio" }}

[[site]]
host="{HOST}"
tls={{cert="leaf.pem", key="leaf.key"}}
[[site.route]]
path="/api/orders"
rewrite="/internal/orders"
upstream="orders"
preserve_host=true
[site.route.forward_auth]
url="http://{IP}:{p["AUTH"]}/verify"
strip_credentials=true
copy_headers={{ Remote-User="X-Authenticated-User", Remote-Groups="X-Authenticated-Groups" }}
[[site.route]]
respond={{status=404,body="not found"}}
"""


def exercise(root, exe, row):
    p = lab.prepare(root)
    for arm in ("C", "M29"):
        is_c = arm == "C"
        cfg = root / ("Caddyfile" if is_c else "site.toml")
        ref.stage(cfg, lab.source(p, "ABC") if is_c else native(p))
        rec = row[arm] = {"config": ref.sha(cfg)}
        if is_c:
            args = ["--config", cfg]
            for action in ("adapt", "validate"):
                ref.command(root, ref.CADDY, action, *args)
                rec[action] = 0
        else:
            args = ["-c", cfg]
            ref.command(root, exe, "check", *args)
            rec["check"] = 0
        trial = lab.Lab(root, p, rec)
        with (
            trial.peers("ABC"),
            ref.process(
                root, [ref.CADDY if is_c else exe, "run", *args], rec, trial.private
            ),
            tls.wait_for(trial.connect, 2) as sock,
        ):
            for label, down in STEPS:
                trial.phase(label, down, "ABC", None if is_c else exe, cfg)
                for _ in range(12):
                    trial.request(sock)
        rec["secret_hits"] = ref.hits(json.dumps(rec).encode(), trial.private)


def audit(out):
    spec = out.with_suffix(".plan.json")
    row = json.loads(out.read_bytes())
    expected = json.loads(spec.read_bytes())
    require(
        ref.sha(spec) == row["seal"]
        and expected["steps"] == STEPS
        and expected["tools"]["caddy"]["sha256"] == ref.PIN,
        "plan",
    )
    result = {}
    for arm in ("C", "M29"):
        rec = row[arm]
        require(
            not rec["secret_hits"] and not rec["log_secret_hits"] and rec["exit"] == 0,
            "privacy",
        )
        for label in ("clients", "auth", "orders"):
            require([r["id"] for r in rec[label]] == list(range(1, 37)), "correlation")
        for c, a, b in zip(rec["clients"], rec["auth"], rec["orders"], strict=True):
            require(
                c["status"] == 200
                and a["status"] == 204
                and c["body"] == b["target"]
                and a["user"] == c["user"]
                and all(a[k] for k in ("uri", "host", "input", "empty", "forwarded"))
                and b["method"] == "POST"
                and all(b[k] for k in ("uri", "host", "identity", "body"))
                and not b["private"]
                and not b["probe"],
                "request boundary",
            )
        require(
            all(
                p["probe"] and p["host"] and p["empty"] and not p["private"]
                for p in rec["probes"]
            ),
            "probe isolation",
        )
        result[arm] = {}
        for idx, (name, down) in enumerate(STEPS):
            step = rec["phases"][idx]
            expected = "AC" if down else "ABC"
            if arm == "M29":
                require(step["targets"][0] == [t in expected for t in "ABC"], "health")
            seq = "".join(r["target"] for r in rec["orders"][idx * 12 : idx * 12 + 12])
            require(
                Counter(seq)
                == Counter(
                    "ACC" * 4
                    if arm == "M29" and down
                    else expected * (12 // len(expected))
                ),
                "RR counts",
            )
            result[arm][name] = seq
    return result


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--kubio", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--audit", type=Path)
    args = parser.parse_args()
    if args.audit:
        print(json.dumps(audit(args.audit)))
    else:
        out = args.output
        seal = out.with_suffix(".plan.json")
        exe = args.kubio.resolve()
        data = plan(exe)
        if args.dry_run:
            ref.stage(seal, json.dumps(data, indent=2) + "\n")
        else:
            require(
                not out.exists() and data == json.loads(seal.read_text()),
                "new output and dry-run",
            )
            row = {"seal": ref.sha(seal)}
            start = lab.clock()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    exercise(Path(tmp), exe, row)
            finally:
                row["elapsed_s"] = (lab.clock() - start) / 1e6
                ref.stage(out, json.dumps(row, indent=2) + "\n")
            print(json.dumps(audit(out)))
