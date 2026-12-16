#!/usr/bin/env python3
"""Exercise P17 with real HTTPS. Without --output run the operator walkthrough."""

import argparse
import json
import os
import secrets
import sys
import tempfile
import time
import tomllib
from pathlib import Path

import replay
import scenarios as spec

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "m30"))
import lab
from lab import IP, ref, require, tls


class Trial(lab.Lab):
    """Use M30 peers and session input. Change only the controlled replies."""

    def handler(self, origin):
        test = self

        class Handler(super().handler(origin)):
            def reply(self, status, data=b"", fields=(), close=False):
                if origin == "AUTH":
                    row = test.row["auth"][-1]
                    if test.control["delay"] == "auth":
                        time.sleep(spec.DELAY_MS / 1000)
                    row["headers"] = test.now()
                elif self.command == "POST":
                    row = test.row["orders"][-1]
                    row["status"] = status = test.control["code"]
                    delay = test.control["delay"]
                    if delay == "header":
                        time.sleep(spec.DELAY_MS / 1000)
                    row["headers"] = test.now()
                    if delay == "body":
                        self.send_response(status)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Content-Length", "2")
                        self.end_headers()
                        self.wfile.write(data)
                        time.sleep(spec.DELAY_MS / 1000)
                        row["body_sent"] = test.now()
                        self.wfile.write(b"!")
                        return
                super().reply(status, data, fields, close)

        return Handler

    def submit(self, sock, rule, case, generation, offset):
        i = len(self.row["clients"]) + 1
        n = i % 2
        cookie = "s=" + secrets.token_hex(16)
        self.cookies[cookie] = i
        self.private.append(cookie)
        self.ids[i] = (lab.ORDER, n, not rule["deny"])
        self.control = rule
        fields = [
            ("Cookie", cookie),
            ("Authorization", "Bearer " + self.tokens[n]),
            ("X-Order", str(i)),
        ]
        item = {
            "id": i,
            "user": n,
            "port": sock.getsockname()[1],
            "case": case,
            "generation": generation,
            "scheduled": offset,
            "start": self.now(),
        }
        self.row["clients"].append(item)
        with ref.request(
            sock, lab.ORDER, fields, self.body + str(i).encode(), method="POST"
        ) as reply:
            item.update(status=reply.status, headers=self.now())
            value = reply.read()
            if rule["delay"] == "body":
                require(value in (b"A!", b"B!"), "tail")
                value = value[:1]
            item.update(
                body=value.decode()
                if value in (b"A", b"B", b"", b"upstream unavailable")
                else "other",
                end=self.now(),
            )
        return item

    def publish(self, key, source, exe, cli, policy):
        opts = [
            "--auth-input",
            "session",
            "--http-listen",
            f"{IP}:{self.ports['HTTP']}",
        ]

        def check(*args):
            p = ref.command(self.root, cli, *args, "--format", "json")
            require(not ref.hits(p.stdout + p.stderr, self.private), "diagnostics")
            json.loads(p.stdout)

        check("inspect", source, *opts)
        outputs = []
        for suffix in ("", "-again"):
            path = self.root / (key + suffix + ".toml")
            check("convert", source, *opts, "--kubio", exe, "--out", path)
            outputs.append(ref.sha(path))
            ref.command(self.root, exe, "check", "-c", path)
            require(
                path.stat().st_mode & 0o777 == 0o600 and ref.sha(path) == outputs[0],
                "publication",
            )
        (pool,) = tomllib.loads(path.read_text())["upstream"].values()
        require(
            pool["passive_health"] is False and pool.get("retries", 0) == 0, "no retry"
        )
        require(
            pool["balance"] == policy["balance"]
            and pool.get("fail_duration_ms") == policy["fail_duration_ms"]
            and pool.get("unhealthy_status", []) == policy["unhealthy_status"]
            and pool.get("unhealthy_latency_ms") == policy["unhealthy_latency_ms"]
            and pool.get("max_fails", 1) == (policy["max_fails"] or 1),
            "converted policy",
        )
        self.row.setdefault("artifacts", {})[key] = {
            "source": ref.sha(source),
            "outputs": outputs,
        }

    def activate(self, key, exe, copy=False):
        cfg = self.root / "site.toml"
        (self.root / (key + ("-again" if copy else "") + ".toml")).replace(cfg)
        hashed = ref.sha(cfg)
        require(hashed == self.row["artifacts"][key]["outputs"][0], "activation")
        if key != "v1" or copy:
            ref.command(self.root, exe, "reload", "-c", cfg)
        self.row.setdefault("activations", []).append(
            {"key": key, "time": self.now(), "hash": hashed}
        )
        return cfg

    def series(self, sock, exe, groups, generation, policy):
        if policy["interval_ms"]:
            self.phase("startup", "", "AB")
        start = self.now()
        self.row.setdefault("clock", []).append(start)
        for label, group in groups.items():
            for request in group:
                if request["probes_down"] is not None:
                    self.phase(label, request["probes_down"], "AB")
                due = request["at_ms"]
                goal = self.now() if due is None else start + 1000 * due
                if goal > self.now():
                    time.sleep(max(0, (goal - self.now()) / 1e6))
                item = self.submit(sock, request, label, generation, goal)
                if exe:
                    s = json.loads(
                        ref.command(
                            self.root, exe, "status", "-c", self.root / "site.toml"
                        ).stdout
                    )
                    policy_rows = s["passive_policies"]
                    (idx,) = [
                        i for i, targets in enumerate(s["targets"]) if len(targets) == 2
                    ]
                    entry = policy_rows[idx]
                    item["snapshot"] = {
                        "us": self.now(),
                        "generation": s["generation"],
                        "up": s["targets"][idx],
                        "policy": entry
                        and {k: entry[k] for k in ("fail_duration_ms", "max_fails")},
                        "targets": entry
                        and [
                            {
                                k: t[k]
                                for k in (
                                    "active_up",
                                    "excluded",
                                    "failures",
                                    "remaining_ms",
                                    "contributions",
                                )
                            }
                            for t in entry["targets"]
                        ],
                    }
                print(
                    f"{label:34} {item['id']:2} {(item['start'] - start) / 1000:8.2f} ms {item['status']} {item['body'] or '-'}",
                    flush=True,
                )


def run(root, exe, cli, name, result):
    policy = spec.CASES[name]
    ports = lab.prepare(root)
    src = root / "Caddyfile"
    ref.stage(src, spec.render(ports, policy))
    for arm in ("C", "K"):
        print(name, arm, flush=True)
        row = result[arm] = {"input": ref.sha(src)}
        trial = Trial(root, ports, row)
        if arm == "C":
            for action in ("adapt", "validate"):
                ref.command(root, ref.CADDY, action, "--config", src)
                row[action] = 0
            cmd = [ref.CADDY, "run", "--config", src]
        else:
            trial.publish("v1", src, exe, cli, policy)
            if name == "off":
                enabled = root / "active.Caddyfile"
                ref.stage(enabled, spec.render(ports, spec.CASES["orders"]))
                trial.publish("v2", enabled, exe, cli, spec.CASES["orders"])
            cfg = trial.activate("v1", exe)
            cmd = [exe, "run", "-c", cfg]
        try:
            with (
                trial.peers("AB"),
                ref.process(root, cmd, row, trial.private),
                tls.wait_for(trial.connect, 2) as sock,
            ):
                trial.series(
                    sock, exe if arm == "K" else None, policy["groups"], 1, policy
                )
                if arm == "K" and name == "off":
                    trial.activate("v2", exe)
                    trial.series(sock, exe, spec.APPLY, 2, spec.CASES["orders"])
                    trial.activate("v1", exe, True)
                    trial.series(sock, exe, spec.ROLLBACK, 3, policy)
        finally:
            row["secret_hits"] = ref.hits(json.dumps(row).encode(), trial.private)
            require(not row["secret_hits"], "ledger privacy")


def plan(tools, short):
    cases = {
        k: v
        for k, v in spec.CASES.items()
        if not short or k in ("off", "orders", "refail")
    }
    return {
        "schema": "m31-windows-1",
        "tools": tools,
        "walkthrough": short,
        "cap_s": 58,
        "estimate_s": {"configuration": 8, "setup_cleanup": 4, "waits_and_orders": 32},
        "sources": {
            f.name: ref.sha(f)
            for f in (
                Path(__file__),
                Path(spec.__file__),
                spec.SOURCE,
                Path(replay.__file__),
                Path(lab.__file__),
                Path(tls.__file__),
                Path(ref.__file__),
            )
        },
        "cases": cases,
        "case_numbers": {
            f"W{i:02}": case
            for i, case in enumerate(
                (c for p in cases.values() for c in p["groups"]), 1
            )
        },
        "K_reload_only": [spec.APPLY, spec.ROLLBACK],
        "margin_ms": spec.MARGIN_MS,
        "max_lateness_ms": spec.JITTER_MS,
        "delay_ms": spec.DELAY_MS,
        "criteria": [
            "Serial POSTs on one TLS connection per profile, alternating synthetic credentials. Exactly one empty GET /verify with original URI, no unauthorized business receipt, no retries or incorrect identity. Stop adoption on violation.",
            "Every step defines the business reply for the selected server, or the proxy result when no peer may receive it. 'either' chooses A or B and 'other' must use only its complement. No destination means 403 if denied or 503 if approved. All-down body differs by design.",
            "Time in monotonic microseconds relative to each lab start. at_ms relative to each generation, null dispatches after previous step or probe barrier. Bracket every failure with peer headers and client response headers. Count per matching status entry plus latency at header receipt. Use auth response to client headers as upper bound, business service time as lower bound for latency. C counts are predictions only. Compare capped K count and lifetime contributions.",
            "Wait for both health receipts and EOF plus 12ms when changing active state. Confirm selection by actual receipts and K status. No inference of exact internal commit times. A probe success must intervene after the second failure before the fourth main order.",
            "Preserve timing uncertainty when dispatch is late or a boundary lies within the margin. No adoption from uncertain evidence. Keep policy-only cases, expected differences and native-only operations separate.",
        ],
    }


def audit(out):
    path = out.with_suffix(".plan.json")
    sealed = json.loads(path.read_bytes())
    doc = json.loads(out.read_bytes())
    require(
        doc["seal"] == ref.sha(path)
        and sealed == plan(sealed["tools"], sealed["walkthrough"])
        and sealed["tools"]["caddy"]["sha256"] == ref.PIN
        and 0 < doc["elapsed_s"] <= sealed["cap_s"],
        "plan and time",
    )
    return replay.audit(doc["profiles"], sealed)


def exercise(out, exe, cli, dry, short=False):
    start = lab.clock()
    sealed = plan(
        {
            key: {"path": str(p), "sha256": ref.sha(p)}
            for key, p in (("kubio", exe), ("cli", cli), ("caddy", ref.CADDY))
        },
        short,
    )
    path = out.with_suffix(".plan.json")
    require(
        not out.exists() and sealed["tools"]["caddy"]["sha256"] == ref.PIN,
        "fresh output and reference pin",
    )
    if dry:
        ref.stage(path, json.dumps(sealed, indent=2) + "\n")
        return
    require(json.loads(path.read_text()) == sealed, "dry run required")
    rows = {}
    try:
        for name in sealed["cases"]:
            rows[name] = {}
            with tempfile.TemporaryDirectory() as d:
                run(Path(d), exe, cli, name, rows[name])
    finally:
        doc = {
            "seal": ref.sha(path),
            "profiles": rows,
            "elapsed_s": (lab.clock() - start) / 1e6,
        }
        ref.stage(out, json.dumps(doc, indent=2) + "\n")
    result = audit(out)
    print("HTTPS", result["differential"], result["grades"])
    require(result["grades"]["uncertain"] == 0, "uncertain windows")


def prepare(root):
    root.mkdir(mode=0o700)
    ports = lab.prepare(root)
    for name in ("off", "orders"):
        ref.stage(root / (name + ".Caddyfile"), spec.render(ports, spec.CASES[name]))
    ref.stage(root / "ports.json", json.dumps(ports))
    print(f"{IP}:{ports['HTTP']}")


def peers(root):
    t = Trial(root, json.loads((root / "ports.json").read_text()), {})
    with t.peers("AB"):
        for name in ("off", "orders", "refail", "all-down", "rollback"):
            if input("Enter to run " + name + ", q to quit > ").strip() == "q":
                break
            with t.connect() as sock:
                policy = spec.CASES[
                    {"all-down": "orders", "rollback": "off"}.get(name, name)
                ]
                t.series(
                    sock,
                    None,
                    spec.APPLY
                    if name == "all-down"
                    else spec.ROLLBACK
                    if name == "rollback"
                    else policy["groups"],
                    1,
                    policy,
                )
            if name == "refail":
                time.sleep(
                    2.2
                )  # let the last manual order age out before the next exercise


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("kubio", "cli", "output", "audit", "prepare", "peers"):
        parser.add_argument("--" + arg, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.audit:
        print(json.dumps(audit(args.audit)))
    elif args.prepare:
        prepare(args.prepare)
    elif args.peers:
        peers(args.peers)
    elif args.kubio and args.cli:
        exe, cli = args.kubio.resolve(), args.cli.resolve()
        if args.output:
            exercise(args.output, exe, cli, args.dry_run)
        else:
            with tempfile.TemporaryDirectory() as d:
                path = Path(d) / "windows.json"
                exercise(path, exe, cli, True, True)
                if not args.dry_run:
                    exercise(path, exe, cli, False, True)
    else:
        parser.error("supply --kubio and --cli")
