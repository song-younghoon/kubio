"""Offline M22.5 check of order, identity, costs, fixed-arrival ledgers and alerts."""

import argparse
import gzip
import json
from pathlib import Path
from statistics import median

from m8_report import require
from m20 import fingerprint
from m20_audit import sample
from m21_perf_report import paired, scrapes
from m22_5_perf import ORIGIN, SCHEMA, check_reference, link_main, plan, source
from m22_report import ledger, tails
from products import digest


def alerts(changes, doubled):
    """Each pair crosses its own strict boundary. Never gate on a median."""
    return {
        "cpu": changes["cpu"]["over_5_pct"] >= 3,
        "rps": changes["rps"]["under_minus_5_pct"] >= 3,
        "p99": doubled >= 2,
    }


def comparison(rows, pair, primary):
    before, after = [[s for s in rows if s["arm"] == a] for a in pair]
    result = paired(before, after, primary)
    for key, data in (("before", before), ("after", after)):
        stats = result[key]
        stats["arm"] = data[0]["arm"]
        if data[0]["case"] == "F":
            for metric in ("launch_p99", "service_p99"):
                stats["median"][metric] = median(s[metric] for s in data)
            for subset in ("top", "late"):
                group = [s[subset] for s in data]
                sums = {k: sum(r[k]["sum_ns"] for r in group if r["n"]) for k in "EDR"}
                stats[subset] = {
                    "n": sum(r["n"] for r in group),
                    "sum_ns": sums,
                    "D_share": sums["D"] / sums["E"] if sums["E"] else None,
                    "over10": {
                        k: sum(r["over10"][k] for r in group)
                        for k in group[0]["over10"]
                    },
                }
    if primary:
        # M21's paired data format is useful. Its alert policy differs from M22.5.
        result["alerts"] = alerts(result["changes"], result["p99_over_2x"])
    return result


def verify_plan(d, seal, wall):
    cfg = d["cfg"]
    require(
        d["schema"] == SCHEMA
        and d["complete"]
        and "interrupted" not in d
        and set(seal) == {"cfg", "schema", "meta"}
        and all(d[k] == v for k, v in seal.items())
        and cfg == plan(cfg["stage"], cfg["cases"]),
        "seal or stage",
    )
    require(
        [r["job"] for r in d["rows"]] == cfg["jobs"]
        and 0 < d["elapsed_s"] <= wall + 0.01 <= cfg["budget"] + 0.01,
        "order or time",
    )


def verify_meta(meta, cfg, path):
    check_reference(meta)
    bins = meta["env"]["executable"]
    names = {j["arm"] for j in cfg["jobs"]}
    require(
        set(meta["templates"]) == names
        and set(bins) == names | {"driver", "rust", "caddy"}
        and len({bins[k]["sha256"] for k in names}) == len(names)
        and all(Path(meta["paths"][k]).name == "kubio-" + k for k in names),
        "build mix-up",
    )
    for name, sha in meta["env"]["inputs"].items():
        if name not in ORIGIN:
            require(digest(source(name)) == sha, "changed harness " + name)
    if cfg["stage"] == "aux":
        require(meta["main_sha256"] == link_main(path, meta), "main digest")


def samples(d, path):
    cfg, meta = d["cfg"], d["meta"]
    result = []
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
        s = sample(row, meta, cfg)
        require(s["valid"] and ("ledger" in row) == s["ledger"], "invalid trial")
        scrapes(row)
        for role, name in (
            ("servers", "server"),
            ("client", "client"),
            ("origin", "origin"),
        ):
            s[name + "_wait_ms"] = (
                sum(
                    t["runqueue_ns"]
                    for scope in row["resources"][role]
                    for t in scope["threads"]
                )
                / 1e6
            )
        if s["ledger"]:
            f = path.with_name(f"{path.stem}-{i:02}.bin.gz")
            require(
                row["ledger"] == {"name": f.name, "sha256": digest(f)},
                "ledger identity",
            )
            s.update(tails(ledger(gzip.decompress(f.read_bytes()), row["metrics"])))
        result.append(s)
    require(end <= d["elapsed_s"] + 0.001, "premature stage end")
    return result


def report(path):
    path = Path(path)
    d = json.loads(path.read_bytes())
    seal = json.loads(path.with_suffix(".plan.json").read_bytes())
    wall = float(path.with_suffix(".time").read_text())
    verify_plan(d, seal, wall)
    cfg, meta = d["cfg"], d["meta"]
    verify_meta(meta, cfg, path)
    rows = samples(d, path)
    primary = cfg["stage"] == "main"
    groups = {}
    issues = {}
    for case in cfg["cases"]:
        selected = [s for s in rows if s["case"] == case]
        groups[case] = {
            pair: comparison(selected, pair, primary)
            for pair in (("AX",) if primary else ("AX", "AR", "RX"))
        }
        flags = groups[case]["AX"].get("alerts", {})
        issues[case] = {
            **flags,
            "errors": any(s["errors"] for s in selected),
            "quality": any(s["slo"] is False for s in selected),
        }
    return {
        "stage": cfg["stage"],
        "sha256": digest(path),
        "elapsed_s": d["elapsed_s"],
        "wall_s": wall,
        "executables": meta["env"]["executable"],
        "issues": issues,
        "groups": groups,
        "samples": rows,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    print(json.dumps(report(parser.parse_args().path), indent=2, allow_nan=False))
