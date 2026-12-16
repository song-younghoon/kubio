"""Recompute split-host relative gates from the complete set of role files."""

import argparse
import json
from pathlib import Path
from statistics import median

import m35_hosts as hosts
from m35_score import compare_blocks, delta

KEYS = ("rps", "cpu", "p99")


def score(spec, folder, *, proof=None):
    if spec["approved"]:
        hosts.attest(spec, proof)
    plan = hosts.campaign(spec)
    evidence = hosts.verify(plan, folder)
    comparisons = {}
    for c in "FWH":
        groups = {}
        for j, w in zip(plan["jobs"], evidence["windows"], strict=True):
            if j["case"] != c:
                continue
            r = {
                "arm": j["arm"],
                "case": c,
                "rps": w["rps"],
                "p99": w["p99_ms"],
                "errors": w["errors"],
                "slo": w["quality"],
            }
            if "proxy" in w["costs"]:
                r["cpu"] = w["costs"]["proxy"]["cpu_us_per_ok"]
            groups.setdefault(j["group"], []).append(r)
        controls = groups["repeat"]
        out = comparisons[c] = {
            "K/K": delta(*controls, fields=KEYS) if controls[0]["cpu"] > 0 else None
        }
        if c != "F":
            out["direct_ratio"] = groups["direct"][0]["rps"] / max(
                r["rps"] for r in groups["main"] + controls
            )
        for name, a, b in [("main", "X", "K"), ("baseline", "A", "X")]:
            if name not in groups:
                continue
            pair = [[r for r in groups[name] if r["arm"] == k] for k in (a, b)]
            key = b + "/" + a
            if any(r["cpu"] <= 0 for r in groups[name]):
                out[key] = {"unverified": "CPU tick resolution"}
                continue
            out[key] = compare_blocks(*pair, c, KEYS)
            out[key]["median"] = {
                k: {metric: median(r[metric] for r in rows) for metric in KEYS}
                for k, rows in zip((a, b), pair, strict=True)
            }
        if "compiler" in groups:
            out["compiler_diagnostic"] = groups["compiler"]
    return {**evidence, "comparisons": comparisons, "external_delivery": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--proof", type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            score(hosts.read(args.manifest), args.folder, proof=args.proof),
            indent=2,
            allow_nan=False,
        )
    )
