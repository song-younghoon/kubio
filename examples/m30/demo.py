#!/usr/bin/env python3
"""Controlled HTTPS exercise. Omit --output to run with a disposable ledger."""

import argparse
import gzip
import json
import os
import secrets
import tempfile
import tomllib
from collections import Counter
from pathlib import Path

import cases
import check
import lab
from cases import CASES, EXTRA, POOLS
from lab import IP, ref, require, tls


def mix(ports, name, digest):
    ab = " ".join(f"{IP}:{ports[o]}" for o in "AB")
    cd = " ".join(f"{IP}:{ports[o]}" for o in "CD")
    removals = "\n".join(f"                header_up -{k}" for k in lab.PRIVATE)
    return f"""        handle /mirror {{
            route {{
                forward_auth {IP}:{ports["AUTH"]} {{
                    uri /verify
                    copy_headers Remote-User>X-Authenticated-User Remote-Groups>X-Authenticated-Groups
                }}
                request_header -Authorization
                request_header -Cookie
                reverse_proxy {ab} {{
                    lb_policy round_robin
                }}
            }}
        }}
        handle /public {{
            reverse_proxy {IP}:{ports["A"]} {{
{removals}
            }}
        }}
        handle /staff {{
            route {{
                basic_auth bcrypt team {{
                    {name} {digest}
                }}
                request_header -Authorization
                request_header -Cookie
                reverse_proxy {cd} {{
                    lb_policy round_robin
                    header_up X-Authenticated-User {{http.auth.user.id}}
                }}
            }}
        }}
"""


def source(ports, profile, extra=""):
    text = lab.source(ports, POOLS[profile])
    if profile == "bare":
        start = text.index(" {\n", text.index("reverse_proxy"))
        end = text.index("\n                }", start) + len("\n                }")
        return text[:start] + text[end:]
    if profile == "implicit":
        return text.replace("                    lb_policy round_robin\n", "")
    if profile == "threshold":
        return text.replace(
            "health_uri /ready",
            "health_uri /ready\n                    health_passes 2",
        )
    if profile == "mixed":
        return text.replace("        handle {\n", extra + "        handle {\n")
    if profile in ("random", "first", "least_conn"):
        return text.replace("lb_policy round_robin", "lb_policy " + profile)
    return text


def convert(trial, exe, cli, src, key, profile):
    root = trial.root
    options = [
        "--auth-input",
        "session",
        "--http-listen",
        f"{IP}:{trial.ports['HTTP']}",
    ]
    if profile == "threshold":
        options.extend(["--probe-counting", "caddy-2.11.9"])
    info = ref.command(root, cli, "inspect", src, *options, "--format", "json")
    require(not ref.hits(info.stdout + info.stderr, trial.private), "inspect privacy")
    row = {"input": ref.sha(src), "outputs": []}
    trial.row.setdefault("artifacts", {})[key] = row
    for suffix in ("", "-copy"):
        out = root / (key + suffix + ".toml")
        reply = ref.command(
            root,
            cli,
            "convert",
            src,
            *options,
            "--kubio",
            exe,
            "--out",
            out,
            "--format",
            "json",
        )
        require(
            not ref.hits(reply.stdout + reply.stderr, trial.private), "convert privacy"
        )
        row["outputs"].append(ref.sha(out))
        ref.command(root, exe, "check", "-c", out)
        require(
            ref.sha(out) == row["outputs"][0] and out.stat().st_mode & 0o777 == 0o600,
            "checked publish",
        )
    pool = tomllib.loads(out.read_text())["upstream"]
    for rule in pool.values():
        require(
            rule.get("passive_health") is False and not rule.get("retries"),
            "passive health or retries",
        )
    row["checked"] = True


def activate(trial, exe, key):
    root = trial.root
    cfg = root / "site.toml"
    (root / (key + ".toml")).replace(cfg)
    digest = ref.sha(cfg)
    require(
        digest == trial.row["artifacts"][key.split("-")[0]]["outputs"][0], "activation"
    )
    if key != "v1":
        ref.command(root, exe, "reload", "-c", cfg)
    trial.row.setdefault("activations", []).append(
        {"key": key, "us": trial.now(), "sha256": digest}
    )


def step(trial, exe, profile, rule, sock):
    watch = "" if profile == "bare" else rule["watch"] or POOLS[profile]
    event = trial.phase(
        rule["label"], rule["down"], watch, exe, trial.root / "site.toml"
    )
    if rule["rule"] == "least":
        with trial.connect() as stream, trial.request(stream, hold=True) as response:
            try:
                for _ in range(rule["samples"] - 1):
                    trial.request(sock)
            finally:
                trial.release.set()
            require(response.read() == b"!", "held tail")
            event["tail"] = trial.now()
    else:
        for i in range(1, rule["samples"] + 1):
            trial.request(sock, rule["path"], allow=i not in rule["deny"])
    counts = Counter(
        b["target"] for b in trial.row["orders"] if b["id"] > event["begin"]
    )
    print(
        f"{rule['label']:22} {' '.join(f'{key}={counts[key]}' for key in 'ABCD')}",
        flush=True,
    )


def run(root, exe, cli, profile, result):
    p = lab.prepare(root)
    extra = ""
    private = []
    if profile == "mixed":
        name = secrets.token_hex(16)
        password = secrets.token_hex(16).encode()
        digest = ref.hasher(root, "bcrypt", password)
        token = ref.token(name, password)
        private.extend((name, password, digest, token))
        extra = mix(p, name, digest)
    src = root / "Caddyfile"
    ref.stage(src, source(p, profile, extra))
    for arm in ("C", "K"):
        print(profile, arm, flush=True)
        row = result[arm] = {"input": ref.sha(src)}
        trial = lab.Lab(root, p, row)
        trial.private.extend(private)
        if profile == "mixed":
            trial.basic, trial.staff = name, token
        if arm == "C":
            args = ["--config", src]
            for action in ("adapt", "validate"):
                ref.command(root, ref.CADDY, action, *args)
                row[action] = 0
            run = [ref.CADDY, "run", *args]
        else:
            convert(trial, exe, cli, src, "v1", profile)
            if profile == "rr3":
                other = root / "standby.Caddyfile"
                ref.stage(
                    other,
                    source(p, "rr2").replace(
                        "lb_policy round_robin", "lb_policy first"
                    ),
                )
                convert(trial, exe, cli, other, "v2", "rr2")
            activate(trial, exe, "v1")
            run = [exe, "run", "-c", root / "site.toml"]
        if profile == "threshold":
            trial.down = "A"
        try:
            with (
                trial.peers("ABCD" if profile == "mixed" else POOLS[profile]),
                ref.process(root, run, row, trial.private),
                tls.wait_for(trial.connect, 2) as sock,
            ):
                for rule in CASES[profile]:
                    step(trial, exe if arm == "K" else None, profile, rule, sock)
                if profile == "rr3" and arm == "K":
                    activate(trial, exe, "v2")
                    step(trial, exe, "rr2", EXTRA[0], sock)
                    activate(trial, exe, "v1-copy")
                    step(trial, exe, "rr3", EXTRA[1], sock)
        finally:
            row["secret_hits"] = ref.hits(json.dumps(row).encode(), trial.private)
            require(not row["secret_hits"], "receipt privacy")


def plan(tools):
    return {
        "schema": "m30-distribution-1",
        "cap_s": 45,
        "estimate_s": {
            "configuration": 5,
            "setup_cleanup": 3,
            "active": 17,
            "distribution": 9,
        },
        "tools": tools,
        "sources": {
            f.name: ref.sha(f)
            for f in (
                Path(__file__),
                Path(lab.__file__),
                Path(check.__file__),
                Path(cases.__file__),
                Path(ref.__file__),
                Path(tls.__file__),
                lab.TEMPLATE,
            )
        },
        "cases": CASES,
        "kubio_rr3_reload": EXTRA,
        "profiles": POOLS,
        "uniform_tolerance_fraction": cases.TOLERANCE,
        "criteria": [
            "Each sample is an independent synthetic POST with session tokens alternating over one verified H1 connection per profile. Verification GET has no body and preserves the query. Exactly one POST for a 200 response. No POST on denied or unavailable.",
            "Wait for probe response and peer EOF in new state, then settle 12 ms. Verify Kubio status separately. No claim that EOF coincides with commit. Observe health through real routing for Caddy. F S F S (passes=2) requires no extra A result between controlled successes.",
            "Serial cyclic order modulo rotation. First eligible in declared order for first. Each random or equal minimum recipient within tolerance of 1/N, N eligible. Least busy excludes the target with an open response body until release. No assertion about completion order for concurrent requests.",
            "No targets means 503 with no origin receipt. Caddy empty body, Kubio upstream unavailable. Denial still 403. No active checks on bare or mirror. Only the AB orders pool excludes B in mixed.",
            "Stop and withhold on failed checks, invalid identity, credentials forwarded, missing or duplicate receipts, release or policy mismatch. No production input.",
        ],
    }


def audit(path):
    seal = path.with_suffix(".plan.json")
    spec = json.loads(seal.read_bytes())
    doc = json.loads(path.read_bytes())
    require(
        spec == plan(spec["tools"])
        and ref.sha(seal) == doc["seal"]
        and spec["tools"]["caddy"]["sha256"] == ref.PIN
        and 0 < doc["elapsed_s"] <= spec["cap_s"],
        "sealed distribution",
    )
    ledger = path.with_suffix(".receipts.json.gz")
    require(ref.sha(ledger) == doc["receipts_sha256"], "receipt integrity")
    rows = json.loads(gzip.decompress(ledger.read_bytes()))
    require(set(rows) == set(CASES), "coverage")
    report = {
        "differential": sum(map(len, CASES.values())),
        "extra": len(EXTRA),
        "arms": {},
        "mutations": check.mutations(rows["rr3"]["K"]),
    }
    for arm in ("C", "K"):
        detail = {}
        counts = Counter()
        for name, pair in rows.items():
            require(pair["C"]["input"] == pair["K"]["input"], "input parity")
            row = pair[arm]
            detail[name] = check.evidence(name, arm, row)
            counts.update(
                {k: len(row[k]) for k in ("clients", "auth", "orders", "probes")}
            )
            counts["denied"] += sum(c["status"] in (401, 403) for c in row["clients"])
        report["arms"][arm] = {"counts": dict(counts), "phases": detail}
    return report


def exercise(out, exe, cli, dry):
    start = lab.clock()
    spec = plan(
        {
            name: {"path": str(p), "sha256": ref.sha(p)}
            for name, p in (("kubio", exe), ("cli", cli), ("caddy", ref.CADDY))
        }
    )
    seal = out.with_suffix(".plan.json")
    ledger = out.with_suffix(".receipts.json.gz")
    require(
        not out.exists()
        and not ledger.exists()
        and spec["tools"]["caddy"]["sha256"] == ref.PIN,
        "fresh output, Caddy pin",
    )
    if dry:
        ref.stage(seal, json.dumps(spec, indent=2) + "\n")
        return
    require(json.loads(seal.read_text()) == spec, "dry run first")
    rows = {}
    try:
        for profile in CASES:
            rows[profile] = {}
            with tempfile.TemporaryDirectory() as tmp:
                run(Path(tmp), exe, cli, profile, rows[profile])
    finally:
        data = json.dumps(rows, separators=(",", ":")).encode()
        with ledger.open("xb") as f:
            f.write(gzip.compress(data, compresslevel=6, mtime=0))
        doc = {
            "seal": ref.sha(seal),
            "receipts_sha256": ref.sha(ledger),
            "elapsed_s": (lab.clock() - start) / 1e6,
        }
        ref.stage(out, json.dumps(doc, indent=2) + "\n")
    result = audit(out)
    print("HTTPS", result["differential"], "Kubio reload", result["extra"])


def prepare(root):
    root.mkdir(mode=0o700)
    p = lab.prepare(root)
    ref.stage(root / "Caddyfile", source(p, "rr3"))
    ref.stage(
        root / "standby.Caddyfile",
        source(p, "rr2").replace("lb_policy round_robin", "lb_policy first"),
    )
    ref.stage(root / "ports.json", json.dumps(p))
    print(f"{IP}:{p['HTTP']}")


def peers(root):
    trial = lab.Lab(root, json.loads((root / "ports.json").read_bytes()), {})
    with trial.peers("ABC"):
        while True:
            key = input(
                "healthy / exclude-B / all-down / all-down-denied / B-only / return / switch-first / rollback / quit > "
            ).strip()
            if key == "quit":
                return
            choices = {rule["label"]: rule for rule in CASES["rr3"] + EXTRA}
            if key in choices:
                with trial.connect() as sock:
                    step(
                        trial,
                        None,
                        "rr2" if key == "switch-first" else "rr3",
                        choices[key],
                        sock,
                    )


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    for opt in ("--kubio", "--cli", "--output", "--audit", "--prepare", "--peers"):
        parser.add_argument(opt, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.audit:
        print(json.dumps(audit(args.audit)))
    elif args.prepare:
        prepare(args.prepare)
    elif args.peers:
        peers(args.peers)
    elif not (args.kubio and args.cli):
        parser.error("supply --kubio and --cli")
    else:
        exe = args.kubio.resolve()
        cli = args.cli.resolve()
        if args.output:
            exercise(args.output, exe, cli, args.dry_run)
        else:
            with tempfile.TemporaryDirectory() as d:
                out = Path(d) / "run.json"
                exercise(out, exe, cli, True)
                if not args.dry_run:
                    exercise(out, exe, cli, False)


if __name__ == "__main__":
    main()
