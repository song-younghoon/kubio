"""Freeze passive counting behavior on pinned Caddy before implementing the policy."""

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/m30"))
from lab import Lab, prepare, ref, require, source, tls

STEPS = {
    "first": [
        "fail_duration 2s|max_fails 2|unhealthy_status 503",
        "AAABAA",
        [0, 300, 800, 1200, 2400, 3200],
    ],
    "zero": ["fail_duration 0|unhealthy_status 503", "AA", [0, 20]],
    "no_window": ["unhealthy_status 503", "AA", [0, 20]],
    "overlap": ["fail_duration 2s|max_fails 2|unhealthy_status 503 5xx", "AB", [0, 20]],
    "repeated": [
        "fail_duration 2s|max_fails 2|unhealthy_status 503 503",
        "AB",
        [0, 20],
    ],
    "third": ["fail_duration 2s|max_fails 3|unhealthy_status 503 503", "AA", [0, 20]],
}


class Controlled(Lab):
    def handler(self, origin):
        class Handler(super().handler(origin)):
            def reply(self, status, data=b"", fields=(), close=False):
                if (
                    self.command == "POST"
                    and origin == "A"
                    and self.headers.get("X-Order") in ("1", "3")
                ):
                    status = 503
                super().reply(status, data, fields, close)

        return Handler


def run(root, row, name):
    opts, _, offsets = STEPS[name]
    ports = prepare(root)
    path = root / "Caddyfile"
    src = (
        source(ports, "AB")
        .replace("lb_policy round_robin", "lb_policy first")
        .replace(
            "health_headers {\n                        X-Probe kubio\n                    }",
            opts.replace("|", "\n                    "),
        )
    )
    ref.stage(path, src)
    row["input"] = ref.sha(path)
    for action in ("adapt", "validate"):
        ref.command(root, ref.CADDY, action, "--config", path)
        row[action] = 0
    lab = Controlled(root, ports, row)
    with (
        lab.peers("AB"),
        ref.process(root, [ref.CADDY, "run", "--config", path], row, lab.private),
        tls.wait_for(lab.connect, 2) as conn,
    ):
        lab.phase(name, "", "AB")
        row["epoch"] = lab.now()
        for target in offsets:
            time.sleep(max(0, (row["epoch"] + target * 1000 - lab.now()) / 1e6))
            lab.request(conn)
    row["hits"] = ref.hits(json.dumps(row).encode(), lab.private)


def audit(path):
    doc = json.loads(path.read_text())
    spec = path.with_suffix(".plan.json")
    require(
        ref.sha(spec) == doc["plan"] and json.loads(spec.read_text()) == plan(), "plan"
    )
    observed = {}
    for name, (_, sequence, offsets) in STEPS.items():
        r = doc[name]
        require(
            not any(
                r[k] for k in ("hits", "log_secret_hits", "exit", "adapt", "validate")
            ),
            "reference",
        )
        require(
            all(
                e["status"] == 200 and e["empty"] and not e["private"]
                for e in r["probes"]
            )
            and {e["target"] for e in r["probes"]} == set("AB"),
            "probe",
        )
        for i, (c, a, b, t, o) in enumerate(
            zip(r["clients"], r["auth"], r["orders"], sequence, offsets, strict=True), 1
        ):
            require(
                c["id"] == a["id"] == b["id"] == i
                and c["start"] <= a["us"] <= b["us"] <= c["end"],
                "order",
            )
            require(
                a["user"] == c["user"]
                and a["status"] == 204
                and all(a[k] for k in ("uri", "host", "input", "empty", "forwarded"))
                and all(b[k] for k in ("uri", "body", "identity", "host"))
                and not (b["private"] or b["probe"])
                and b["method"] == "POST",
                "boundary",
            )
            require(
                c["body"] == b["target"] == t
                and c["status"] == (503 if i in (1, 3) else 200),
                "origin",
            )
            require(abs(c["end"] - r["epoch"] - o * 1000) < 125000, "inconclusive")
        observed[name] = "".join(x["target"] for x in r["orders"])
    return observed


def plan():
    return {
        "source": ref.sha(Path(__file__)),
        "caddy": ref.PIN,
        "cap_s": 15,
        "estimate_s": 8,
        "steps": STEPS,
        "rule": "First and third A POST yield 503, other origin replies 200. Require all completions <125ms from plan else inconclusive. Every ID needs one empty auth GET, one authorized delivery and no credential marker.",
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--output", type=Path)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--audit", type=Path)
    args = p.parse_args()
    if args.audit:
        print(json.dumps(audit(args.audit)))
    else:
        path = args.output
        spec = path.with_suffix(".plan.json")
        require(ref.sha(ref.CADDY) == ref.PIN and not path.exists(), "pin")
        if args.dry_run:
            ref.stage(spec, json.dumps(plan(), indent=2) + "\n")
        else:
            require(json.loads(spec.read_text()) == plan(), "dry-run")
            doc = {"plan": ref.sha(spec)}
            try:
                for name in STEPS:
                    with tempfile.TemporaryDirectory() as d:
                        doc[name] = {}
                        run(Path(d), doc[name], name)
            finally:
                ref.stage(path, json.dumps(doc, indent=2) + "\n")
            print(json.dumps(audit(path)))
