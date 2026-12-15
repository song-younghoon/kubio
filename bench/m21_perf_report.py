"""Offline paired comparisons for M21. No benchmark processes or sockets."""

import csv
import json
import math
from itertools import pairwise
from pathlib import Path
from statistics import median

from m8_report import require
from m20 import HERE, fingerprint
from m20_audit import headroom, load, sample
from products import digest

FIELDS = ("rps", "cpu", "p99", "pss", "fds")
M20 = HERE / "results/m20"


def connections(rows):
    """Keep medians of per-run rates and pooled, request-weighted rates distinct."""
    ok = sum(r["ok"] for r in rows)
    require(rows and all(r["ok"] > 0 for r in rows), "zero success denominator")
    result = {"ok": ok}
    for key in ("new", "unused"):
        counts = [r[key] for r in rows]
        rates = [10000 * r[key] / r["ok"] for r in rows]
        if key == "new":
            require(
                all(math.isclose(v, r["new_per_10k"]) for r, v in zip(rows, rates, strict=True)),
                "wrong denominator for upstream connections",
            )
        result[key] = {
            "counts": counts,
            "total": sum(counts),
            "per_10k": rates,
            "median_per_10k": median(rates),
            "pooled_per_10k": 10000 * sum(counts) / ok,
        }
    return result


def historical():
    """Check M20's W rows against original origin counters and the displayed cells."""
    _, samples, _, _ = load(M20, ("smoke", "quick"))
    with (M20 / "samples.csv").open() as f:
        ledger = list(csv.DictReader(f))
    table = (HERE / "M20.md").read_text().split("## W · ", 1)[1].split("## M · ", 1)[0]
    result = {}
    for arm, label in (("K", "Kubio"), ("P", "Kubio PGO")):
        trials = [s for s in samples if s["arm"] == arm and s["case"] == "W"]
        exported = [s for s in ledger if s["arm"] == arm and s["case"] == "W"]
        require(len(trials) == 2, "expected two M20 W trials")
        for row, out in zip(trials, exported, strict=True):
            require(
                all(
                    float(out[k]) == row[k]
                    for k in ("ok", "new", "first", "unused", "new_per_10k", "block", "pos")
                ),
                "M20 W CSV accounting",
            )
            line = (
                f"| {row['block']}.{row['pos']} · {label} | {row['new']:,} | {row['first']:,} | "
                f"{row['unused']:,} | {row['reused']:,} | {row['reuse']:,.5f} | {row['new_per_10k']:,.4f} |"
            )
            require(table.count(line) == 1, "M20 W table accounting")
        result[arm] = connections(trials)
    return result


def scrapes(row):
    events = row.get("scrapes", [])
    if not row["job"]["scrape"]:
        require(not events, "unexpected metric collection")
        return None
    t = row["window_ns"]
    collected = [s for s in events if t["sent"] <= s["start_ns"] < s["end_ns"] <= t["received"]]
    require(len(collected) >= 2, "no observed metrics interval")
    counts = []
    for event in collected:
        fields = [
            line.split()[1]
            for line in event["payload"].splitlines()
            if line.startswith("kubio_requests_total ")
        ]
        require(len(fields) == 1, "expected kubio_requests_total")
        counts.append(int(fields[0]))
    elapsed = [(b["start_ns"] - a["start_ns"]) / 1e6 for a, b in pairwise(collected)]
    # One readiness GET precedes warmup. Snapshot counts may include requests
    # still in progress. Use starts, not client completions, as the upper bound.
    initial = 1 + row["warmup"]["started"]
    require(
        initial <= counts[0]
        and counts[-1] <= initial + row["metrics"]["started"]
        and all(x < y for x, y in pairwise(counts))
        and min(elapsed) > 0,
        "metrics not tracking score requests",
    )
    return {"count": len(counts), "intervals_ms": elapsed, "requests_total": counts}


def summarize(rows):
    keys = (
        *FIELDS,
        "server_cores",
        "origin_cores",
        "client_cores",
        "server_wait_ms",
        "origin_wait_ms",
        "client_wait_ms",
        "host_sibling_busy",
    )
    return {
        "median": {k: median(s[k] for s in rows) for k in keys},
        "totals": {
            k: sum(s[k] for s in rows)
            for k in (
                "planned",
                "started",
                "ok",
                "errors",
                "missed",
                "timeouts",
                "bad_status",
                "transport_errors",
                "invalid_response",
                "http_503",
            )
        },
        "pass_count": sum(s["slo"] is True for s in rows) if rows[0]["case"] == "F" else None,
        "upstream": connections(rows),
    }


def paired(before, after, primary=True):
    n = 4 if primary else 2
    expected = list(range(1, n + 1))
    require(
        all([s["block"] for s in rows] == expected for rows in (before, after)), "incomplete or reordered pair"
    )
    fields = {}
    for key in FIELDS:
        require(all(s[key] > 0 for s in before), "zero paired denominator")
        deltas = [100 * (b[key] - a[key]) / a[key] for a, b in zip(before, after, strict=True)]
        fields[key] = {
            "pct": deltas,
            "median_pct": median(deltas),
            "increases": sum(v > 0 for v in deltas),
            "decreases": sum(v < 0 for v in deltas),
            "over_5_pct": sum(v > 5 + 1e-9 for v in deltas),
            "under_minus_5_pct": sum(v < -5 - 1e-9 for v in deltas),
        }
    cpu, rps = fields["cpu"], fields["rps"]
    doubled = sum(b["p99"] > 2 * a["p99"] for a, b in zip(before, after, strict=True))
    result = {"before": summarize(before), "after": summarize(after), "changes": fields, "p99_over_2x": doubled}
    if primary:
        result["alerts"] = {
            "cpu": cpu["increases"] >= 3 and cpu["median_pct"] > 5 + 1e-9,
            "rps": rps["decreases"] >= 3 and rps["median_pct"] < -5 - 1e-9,
            "p99": doubled >= 2,
        }
    if before[0]["case"] == "F":
        result["quality"] = [
            {"block": a["block"], "before": a["slo"], "after": b["slo"]}
            for a, b in zip(before, after, strict=True)
        ]
    return result


def validate(raw, seal, expected):
    require(
        set(seal) == {"schema", "cfg", "meta"}
        and raw["schema"] == "m21-perf"
        and all(raw[k] == v for k, v in seal.items())
        and raw["cfg"] == expected
        and raw["complete"]
        and not raw["in_flight"],
        "not a sealed complete M21 run",
    )
    require(
        raw["elapsed_s"] <= expected["budget"] and [r["job"] for r in raw["rows"]] == expected["jobs"],
        "budget, missing row, duplicate row or order violation",
    )
    meta = raw["meta"]
    exe = meta["env"]["executable"]
    prior = json.loads((M20 / "manifest.json").read_text())
    require(
        all(meta["prior"][k] == prior["executables"][k] for k in ("K", "P", "driver", "rust"))
        and all(meta["env"]["inputs"][k] == v for k, v in prior["inputs"].items()),
        "wrong M20 baseline",
    )
    require(
        meta["templates"]["A"] == meta["templates"]["B"]
        and exe["A"] != exe["B"]
        and meta["prior"]["P"] not in (exe["A"], exe["B"]),
        "wrong binary or configuration",
    )
    samples = []
    end = 0
    for r in raw["rows"]:
        require(
            r["digest"] == fingerprint({k: v for k, v in r.items() if k != "digest"}), "row content changed"
        )
        require(
            end <= r["start_s"] and r["elapsed_s"] >= expected["duration"] + expected["warmup"],
            "overlap or invalid duration",
        )
        end = r["start_s"] + r["elapsed_s"]
        s = sample(r, meta, expected)
        require(s["valid"], "invalid row")
        s["collection"] = scrapes(r)
        for role in ("servers", "origin", "client"):
            # schedstat accounts OS thread waiting, not Tokio task or pool queueing.
            key = "server" if role == "servers" else role
            s[key + "_wait_ms"] = (
                sum(t["runqueue_ns"] for scope in r["resources"][role] for t in scope["threads"]) / 1e6
            )
        if s["arm"] == "direct":
            s["origin_wait_ms"], s["server_wait_ms"] = s["server_wait_ms"], None
        samples.append(s)
    require(end <= raw["elapsed_s"] + 0.001, "stage ends before final row")
    return samples


def report(path: Path, expected):
    raw = json.loads(path.read_text())
    seal = json.loads(path.with_suffix(".plan.json").read_text())
    samples = validate(raw, seal, expected)
    main = {}
    for case in "HWF":
        rows = [s for s in samples if s["group"] == "main" and s["case"] == case]
        main[case] = paired([r for r in rows if r["arm"] == "A"], [r for r in rows if r["arm"] == "B"])
    off = [s for s in samples if s["group"] == "scrape" and not s["scrape"]]
    on = [s for s in samples if s["scrape"]]
    exe = raw["meta"]["env"]["executable"]
    return {
        "source_sha256": digest(path),
        "elapsed_s": raw["elapsed_s"],
        "executables": exe,
        "same_as_m20": {
            a: exe[a] == raw["meta"]["prior"][b]
            for a, b in (("A", "K"), ("rust", "rust"), ("driver", "driver"))
        },
        "main": main,
        "scrape": paired(off, on, False),
        "scrape_events": [s["collection"] for s in on],
        "direct_over_fastest": {k: v for k, v in headroom(samples).items() if k in "HW"},
        "m20_W": historical(),
        "samples": samples,
    }
