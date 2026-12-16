"""Replay the M35 closed and open loops without invoking binaries or trusting totals."""

import argparse
import csv
import gzip
import io
import json
import math
from pathlib import Path
from statistics import median

from experiment import digest
from m8_report import require
from m20 import fingerprint
from m20_audit import sample
from m22_report import ledger, tails
from m35_perf import HERE, ORIGINAL, REVISIONS, SOURCES, placement, plan

FIELDS = (
    "rps",
    "cpu",
    "p50",
    "p95",
    "p99",
    "rss",
    "pss",
    "fds",
    "new_per_10k",
    "unused",
    "reuse",
    "client_cores",
    "origin_cores",
    "client_wait_ms",
    "server_wait_ms",
    "origin_wait_ms",
    "host_sibling_busy",
)
PAIR = ("rps", "cpu", "p99", "pss", "fds")
CSV = (
    "index",
    "group",
    "case",
    "block",
    "pos",
    "arm",
    "ok",
    "errors",
    "missed",
    "planned",
    "timeouts",
    "bad_status",
    "transport_errors",
    "invalid_response",
    "slo",
    "seconds",
    "sockets",
    "new",
    "first",
    "reused",
    "throttle_us",
    "launch_p99",
    "service_p99",
    *FIELDS,
)


def audit_meta(m):
    e = m["env"]
    require(
        e["inputs"] == {k: digest(HERE / k) for k in SOURCES},
        "measurement source drift",
    )
    require(
        e["versions"]["rust"].startswith("rustc 1.100.1 ")
        and set(e["executable"]) == set(m["paths"]) == {"X", "K", "driver", "rust"},
        "toolchain",
    )
    require(len({e["executable"][k]["sha256"] for k in m["paths"]}) == 4, "binary mix")
    for arm in "XK":
        b = m["builds"][arm]
        require(
            b["original_sha256"] == ORIGINAL[arm]
            and b["commit"] == REVISIONS[arm]
            and b["features"] == ["http3"]
            and b["access_log"] is False
            and b["release_flags"] == ["--release", "--locked", "--offline"],
            "build",
        )
        require(
            m["paths"][arm] == b["source"] + "/target/release/kubio", "product path"
        )
    for f, sha in m["builds"]["K"]["inputs"].items():
        require(digest(HERE.parent / f) == sha, "K source " + f)
    frozen = json.loads((HERE / "results/m22_5/build/arms.json").read_bytes())[
        "current"
    ]
    for f, sha in frozen.items():
        require(m["builds"]["X"]["inputs"][f] == sha, "X input " + f)
    ref = json.loads((HERE / "results/m22_5/main.plan.json").read_bytes())["meta"]
    old = ref["templates"]["X"]["kubio.toml"]
    fixture = old.replace(
        str(Path(ref["paths"]["driver"]).parent), str(Path(m["paths"]["driver"]).parent)
    )
    require(m["templates"] == {a: {"kubio.toml": fixture} for a in "XK"}, "proxy input")
    layout = m["layout"]
    require(
        [len(layout[r]) for r in ("product", "origin", "client")] == [2, 2, 4]
        and len(
            {
                layout["siblings"][str(c)]
                for r in ("product", "origin", "client")
                for c in layout[r]
            }
        )
        == 6,
        "role affinity",
    )


def score_one(row, meta, cfg, root, i):
    j = row["job"]
    s = sample(row, placement(meta, j), cfg)
    require(s["valid"] and not row.get("scrapes"), "invalid or scraped")
    m = row["metrics"]
    z = row["resources"]
    s["rss"] = z["peak"]["servers"]["rss_kib"]
    s["index"] = i
    for role, name in (
        ("client", "client"),
        ("servers", "server"),
        ("origin", "origin"),
    ):
        s[name + "_wait_ms"] = (
            sum(t["runqueue_ns"] for g in z[role] for t in g["threads"]) / 1e6
            if z[role]
            else None
        )
    if s["arm"] == "direct":
        s["origin_wait_ms"], s["server_wait_ms"] = s["server_wait_ms"], None
    raw = z["servers"][0]
    require(
        math.isclose(s["cpu"], (raw["user_s"] + raw["system_s"]) * 1e6 / m["ok"])
        and math.isclose(s["rps"], m["ok"] * 1e9 / (m["duration_ns"] + m["drain_ns"])),
        "denominator",
    )
    require(("ledger" in row) == (s["case"] == "F") == s["ledger"], "missing ledger")
    if s["ledger"]:
        require(m["planned"] == 36000, "F count")
        path = root / f"perf-{i:02}.bin.gz"
        require(row["ledger"] == {"sha256": digest(path), "name": path.name}, "F file")
        requests = ledger(gzip.decompress(path.read_bytes()), m)
        s.update(tails(requests))
        s["exact_p99"] = (
            sorted(v[0] for v in requests)[math.ceil(len(requests) * 0.99) - 1] / 1e6
        )
        require(
            s["slo"] == (s["p99"] <= 10 and s["missed"] + s["errors"] <= 36),
            "F quality",
        )
    return s


def delta(a, b, fields=PAIR):
    return {name: 100 * (b[name] - a[name]) / a[name] for name in fields}


def compare_blocks(before, after, c, fields=PAIR):
    """Apply the same strict four-block thresholds to independently measured roles."""
    require(len(before) == len(after) == 4, "incomplete pair set")
    main = [*before, *after]
    require(all(r[k] > 0 for r in before for k in fields), "undefined change")
    pairs = [delta(x, k, fields) for x, k in zip(before, after, strict=True)]
    flags = {
        "cpu": sum(p["cpu"] > 5 for p in pairs),
        "rps": sum(p["rps"] < -5 for p in pairs),
        "p99": sum(p["p99"] > 100 for p in pairs),
    }
    losses = sum(p["rps"] < 0 for p in pairs)
    alerts = [k for k in flags if flags[k] >= (2 if k == "p99" else 3)]
    if losses == 4 and c == "W":
        alerts.append("direction")
    if any(r["errors"] or r["slo"] is False for r in main):
        alerts.append("quality")
    return {
        "pairs": pairs,
        "exceedances": flags,
        "alerts": alerts,
        "median_pct": {k: median(p[k] for p in pairs) for k in fields},
        "increases": {k: sum(p[k] > 0 for p in pairs) for k in fields},
        "losses": losses,
    }


def outcomes(rows, c):
    def aggregate(group):
        metrics = FIELDS + (
            ("launch_p99", "service_p99", "exact_p99") if c == "F" else ()
        )
        res = {
            k: {"median": median(values), "low": min(values), "high": max(values)}
            for k in metrics
            if (values := [r[k] for r in group])
        }
        res.update(
            {
                k: sum(r[k] for r in group)
                for k in (
                    "ok",
                    "errors",
                    "timeouts",
                    "missed",
                    "planned",
                    "invalid_response",
                    "transport_errors",
                    "bad_status",
                )
            }
        )
        res["quality"] = sum(not r["errors"] and r["slo"] is not False for r in group)
        if c == "F":
            for key in ("late", "top"):
                mix = [r[key] for r in group]
                sums = {k: sum(r[k]["sum_ns"] for r in mix if r["n"]) for k in "EDR"}
                res[key] = {
                    "n": sum(r["n"] for r in mix),
                    "sum_ns": sums,
                    "D_share": sums["D"] / sums["E"] if sums["E"] else None,
                    "over10": {
                        k: sum(r["over10"][k] for r in mix) for k in mix[0]["over10"]
                    },
                }
        return res

    main = [r for r in rows if r["case"] == c and r["group"] == "main"]
    arms = {a: [r for r in main if r["arm"] == a] for a in "XK"}
    for group in arms.values():
        require(
            [r["block"] for r in group] == [1, 2, 3, 4], "missing or reordered pair"
        )
    out = compare_blocks(arms["X"], arms["K"], c)
    out["arms"] = {k: aggregate(v) for k, v in arms.items()}
    if c in "FW":
        out["KK"] = delta(
            *(r for r in rows if r["group"] == "repeat" and r["case"] == c)
        )
    if c in "WH":
        peak = max(
            r["rps"]
            for r in rows
            if r["case"] == c and r["group"] in ("main", "repeat")
        )
        out["fastest_proxy"] = peak
        out["headroom"] = {
            r["group"]: r["rps"] / peak
            for r in rows
            if r["case"] == c and r["group"] in ("before", "after")
        }
    return out


def verify_order(cfg, rows):
    expected = (
        [("before", c, "direct") for c in "HW"]
        + [("repeat", c, "K") for c in "FFWW"]
        + [("main", c, a) for c in "FWH" for a in "XKKXKXXK"]
        + [("after", c, "direct") for c in "WH"]
    )
    require(
        [(j["group"], j["case"], j["arm"]) for j in cfg["jobs"]] == expected
        and [r["job"] for r in rows[:32]] == cfg["jobs"],
        "main order",
    )


def report(root):
    d = json.loads((root / "perf.json").read_bytes())
    seal = json.loads((root / "perf.plan.json").read_bytes())
    require(
        d["complete"]
        and all(d[k] == seal[k] for k in ("schema", "meta", "cfg"))
        and seal["cfg"] == plan(),
        "incomplete, drift",
    )
    meta = d["meta"]
    audit_meta(meta)
    verify_order(d["cfg"], d["rows"])
    prev = 0
    samples = []
    for i, r in enumerate(d["rows"], 1):
        require(
            prev <= r["start_s"]
            and r["elapsed_s"] >= 4
            and fingerprint({k: v for k, v in r.items() if k != "digest"})
            == r["digest"],
            "overlap or fingerprint",
        )
        prev = r["start_s"] + r["elapsed_s"]
        samples.append(score_one(r, meta, d["cfg"], root, i))
    require(prev <= d["elapsed_s"] <= 180, "time")
    groups = {c: outcomes(samples, c) for c in "FWH"}
    selected = next((c for c in "FWH" if groups[c]["alerts"]), None)
    require(d["flag"] == selected, "diagnostic trigger")
    ext = d["cfg"]["diagnostics"][selected] if selected else []
    if d.get("omitted"):
        require(selected and prev > 161, "unexplained omission")
        ext = []
    require([r["job"] for r in d["rows"][32:]] == ext, "diagnostic order")
    return {
        "groups": groups,
        "flag": selected,
        "samples": samples,
        "elapsed_s": d["elapsed_s"],
    }


def csv_text(rows):
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf, fieldnames=CSV, extrasaction="ignore", lineterminator="\n"
    )
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()


def tampering(root):
    """Exercise the semantic gates separately from row fingerprints."""
    import copy

    from m20_counts import check_window

    d = json.loads((root / "perf.json").read_bytes())
    rows = d["rows"]
    reject = []

    def bad(label, fn):
        try:
            fn()
        except (ValueError, AssertionError):
            reject.append(label)
            return
        raise AssertionError(f"accepted {label}")

    i = next(
        i
        for i, r in enumerate(rows, 1)
        if r["job"]["case"] == "F"
        and r["metrics"]["service_p99_ms"] != r["metrics"]["launch_p99_ms"]
    )
    row = rows[i - 1]
    raw = gzip.decompress((root / f"perf-{i:02}.bin.gz").read_bytes())
    m = row["metrics"]
    bad(
        "swapped D/R",
        lambda: ledger(
            raw,
            dict(
                m, launch_p99_ms=m["service_p99_ms"], service_p99_ms=m["launch_p99_ms"]
            ),
        ),
    )
    bad("concealed miss", lambda: ledger(raw, dict(m, missed=m["missed"] - 1)))
    bad("truncated tickets", lambda: ledger(raw[:-32], m))
    bad(
        "wrong response body",
        lambda: check_window(dict(m, sha256="0" * 64), "F", 3, row["target"]),
    )
    bogus = copy.deepcopy(row)
    bogus["resources"]["servers"][0]["cpu_s"] *= 1.1
    bad("CPU denominator", lambda: score_one(bogus, d["meta"], d["cfg"], root, i))
    bad(
        "RPS denominator",
        lambda: check_window(dict(m, seconds=m["seconds"] + 1), "F", 3, row["target"]),
    )
    bad(
        "window order",
        lambda: verify_order(d["cfg"], rows[:6] + [rows[7], rows[6]] + rows[8:]),
    )
    bogus = copy.deepcopy(row)
    bogus["origin_events"]["after"]["stats"]["calls"] += 1
    bad("extra origin call", lambda: score_one(bogus, d["meta"], d["cfg"], root, i))
    bad(
        "wrong build",
        lambda: score_one(
            dict(row, server=dict(row["server"], path="/other")),
            d["meta"],
            d["cfg"],
            root,
            i,
        ),
    )
    return reject


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--csv", action="store_true")
    args = parser.parse_args()
    score = report(args.root)
    if args.csv:
        (args.root / "samples.csv").write_text(csv_text(score["samples"]))
    print(json.dumps(score, allow_nan=False, indent=2))
