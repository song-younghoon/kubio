"""Independently replay M22 ticket identities, component distributions and paired gates."""

import argparse
import gzip
import json
import math
import struct
from collections import Counter
from pathlib import Path
from statistics import median

from m8_report import require
from m20 import fingerprint
from m20_audit import sample
from m20_counts import _bucket
from m21_perf_report import scrapes
from m22_perf import layout_for, plan
from products import digest

LIMIT = 10_000_000


def pct(values, n):
    seq = sorted(values)
    return seq[(len(seq) * n + 99) // 100 - 1]


def ledger(raw, m):
    require(len(raw) == 32 * m["planned"] and m["planned"] > 0, "ledger length")
    rows = []
    counts = Counter()
    for i, (t0, t1, t2, state) in enumerate(struct.iter_unpack("<qqqq", raw)):
        require(state in (0, 1, 2), "ticket status")
        if not state:
            require(t0 == t1 == t2 == 0, "miss with times")
            counts["missed"] += 1
            continue
        require(
            t0 == i * 10**9 // 12000
            and t0 <= t1 < m["duration_ns"]
            and t1 <= t2 <= m["duration_ns"] + m["drain_ns"],
            "ticket grid or deadline",
        )
        key = "ok" if state == 1 else "errors"
        counts[key] += 1
        if t2 >= m["duration_ns"]:
            counts["after_window_" + key] += 1
        if state == 1:
            e, d, r = t2 - t0, t1 - t0, t2 - t1
            require(e == d + r, "clock mismatch")
            rows.append((e, d, r, i))
    for k in ("ok", "errors", "missed", "after_window_ok", "after_window_errors"):
        require(counts[k] == m[k], "ticket counter " + k)
    require(
        dict(Counter(str(_bucket(r[0])) for r in rows)) == m["histogram"],
        "wrong success histogram",
    )
    for i, k in enumerate(("p99_ms", "launch_p99_ms", "service_p99_ms")):
        require(
            _bucket(pct([r[i] for r in rows], 99)) / 1e6 == m[k],
            "percentile mismatch " + k,
        )
    return rows


def tails(rows):
    def partition(group):
        # Boolean pair orders the four mutually exclusive >10 ms classes.
        labels = ["sum_only", "R_only", "D_only", "both"]
        counts = Counter(
            labels[2 * (d > LIMIT) + (r > LIMIT)] for e, d, r, _ in group if e > LIMIT
        )
        result = {"n": len(group), "over10": {k: counts[k] for k in labels}}
        if group:
            for i, key in enumerate("EDR"):
                values = [r[i] for r in group]
                result[key] = {
                    "sum_ns": sum(values),
                    "ms": {f"p{p}": pct(values, p) / 1e6 for p in (50, 95, 99, 100)},
                }
            for key in "DR":
                result[key]["share"] = result[key]["sum_ns"] / result["E"]["sum_ns"]
        return result

    ranked = sorted(rows, key=lambda r: (-r[0], r[3]))
    return {
        "top": partition(ranked[: math.ceil(len(rows) / 100)]),
        "late": partition([r for r in ranked if r[0] > LIMIT]),
    }


def compare(rows, left, right):
    pairs = []
    for a, b in zip(left, right, strict=True):
        require(a["block"] == b["block"] and a["case"] == b["case"], "wrong pair")
        pairs.append(
            {
                k: 100 * (b[k] / a[k] - 1)
                for k in ("rps", "cpu", "p99", "pss", "fds", "client_cores")
            }
        )
    doubled = sum(b["p99"] > 2 * a["p99"] for a, b in zip(left, right, strict=True))
    return {
        "pairs": pairs,
        "median_pct": {k: median(p[k] for p in pairs) for k in pairs[0]},
        "p99_over_2x": doubled,
        "alerts": {
            "p99": doubled >= 2,
            "cpu": rows[0]["case"] != "F" and all(p["cpu"] > 5 + 1e-9 for p in pairs),
            "rps": rows[0]["case"] != "F" and all(p["rps"] < -5 - 1e-9 for p in pairs),
        },
    }


def report(path, points=None):
    d = json.loads(path.read_bytes())
    seal = json.loads(path.with_suffix(".plan.json").read_bytes())
    cfg = d["cfg"]
    require(
        d["schema"] == "m22"
        and d["complete"]
        and all(d[k] == v for k, v in seal.items())
        and set(seal) == {"cfg", "schema", "meta"}
        and cfg == plan(cfg["stage"]),
        "seal or stage",
    )
    require(
        [r["job"] for r in d["rows"]] == cfg["jobs"]
        and d["elapsed_s"] <= cfg["budget"],
        "order or time",
    )
    meta = d["meta"]
    require(
        all(
            template == meta["templates"]["B"]
            for template in meta["templates"].values()
        ),
        "different configs",
    )
    samples = []
    end = 0
    for i, row in enumerate(d["rows"], 1):
        require(
            fingerprint({k: v for k, v in row.items() if k != "digest"})
            == row["digest"],
            "row integrity",
        )
        require(
            end <= row["start_s"]
            and row["elapsed_s"] >= cfg["warmup"] + cfg["duration"],
            "overlap or short trial",
        )
        end = row["start_s"] + row["elapsed_s"]
        s = sample(row, {**meta, "layout": layout_for(meta, row["job"])}, cfg)
        require(s["valid"] and ("ledger" in row) == s["ledger"], "invalid trial")
        s["collection"] = scrapes(row)
        s["wait_ms"] = {
            role: sum(
                t["runqueue_ns"]
                for scope in row["resources"][role]
                for t in scope["threads"]
            )
            / 1e6
            for role in ("servers", "origin", "client")
        }
        if s["arm"] == "direct":
            s["wait_ms"]["origin"] = s["wait_ms"].pop("servers")
        if s["ledger"]:
            f = path.with_name(f"{path.stem}-{i:02}.bin.gz")
            require(
                row["ledger"] == {"name": f.name, "sha256": digest(f)},
                "ledger identity",
            )
            rows = ledger(gzip.decompress(f.read_bytes()), row["metrics"])
            s.update(tails(rows))
            if points is not None:
                points.append((cfg["stage"], i, s, rows))
        samples.append(s)
    require(end <= d["elapsed_s"] + 0.001, "premature stage end")
    groups = {}
    for group, case in dict.fromkeys((s["group"], s["case"]) for s in samples):
        rows = [s for s in samples if (s["group"], s["case"]) == (group, case)]
        if group in ("origin", "checks"):
            continue

        def is_left(s, group=group):
            if group == "repeat":
                return s["pos"] == 1
            if group == "overhead":
                return not s["ledger"]
            return s["arm"] == ("B" if cfg["stage"] == "final" else "A")

        groups[group + case] = compare(
            rows, [s for s in rows if is_left(s)], [s for s in rows if not is_left(s)]
        )
    return {
        "elapsed_s": d["elapsed_s"],
        "sha256": digest(path),
        "groups": groups,
        "samples": samples,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    print(json.dumps(report(parser.parse_args().path), indent=2, allow_nan=False))
