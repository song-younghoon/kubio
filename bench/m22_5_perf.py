"""Sealed M22.5 general-build comparisons on the unchanged M22 local harness.

Run each stage once with --dry-run and then with identical arguments. Capture
wall time including command startup as <output stem>.time with GNU time -f %e.
Use main.json and aux.json in a new results directory. The optional --cases HW
runs the two three-way comparisons within the same 60 second allowance.
"""

import argparse
import gzip
import json
import os
import signal
import tempfile
import time
from pathlib import Path

import products
from experiment import checkpoint, environment, exclusive, stamp
from m8 import expire, work
from m8_report import require
from m11_cpu import topology
from m20 import HERE, fingerprint, persist
from m20_sample import configure, normalized
from m21_perf import trial

BASE_SHA = "301022dea0bb1b722b47b4a8121567cdee8a00d4"
BUDGET = {"main": 150, "aux": 60}
SCHEMA = "m22.5-perf"
ORIGIN = {"Cargo.lock", "Cargo.toml", "main.rs"}


def plan(stage, cases=None):
    require(stage in BUDGET, "unknown stage")
    aux = stage == "aux"
    if cases is None:
        cases = "H" if aux else "HWF"
    require(
        (
            1 <= len(cases) <= 2
            and len(set(cases)) == len(cases)
            and set(cases) <= set("HWF")
        )
        if aux
        else cases == "HWF",
        "main requires HWF; aux accepts one or two distinct cases from HWF",
    )
    orders = ("ARX", "XRA") if aux else ("AX", "XA", "XA", "AX")
    jobs = [
        {
            "group": stage,
            "case": case,
            "arm": arm,
            "block": block,
            "pos": pos,
            "scrape": False,
            "ledger": case == "F",
        }
        for case in cases
        for block, order in enumerate(orders, 1)
        for pos, arm in enumerate(order, 1)
    ]
    # The M22 final campaign spent ~0.10 s/window outside the 4 s of load.
    overhead, reserve = (0.45, 4) if aux else (0.55, 5)
    estimate = round(2 + len(jobs) * (4 + overhead) + reserve, 2)
    require(estimate <= BUDGET[stage], "over budget")
    return {
        "stage": stage,
        "cases": cases,
        "jobs": jobs,
        "phase": "L2",
        "warmup": 1,
        "duration": 3,
        "budget": BUDGET[stage],
        "setup_cleanup_per_window_s": overhead,
        "prepare_s": 2,
        "reserve_s": reserve,
        "estimate_s": estimate,
        "rules": [
            "Main per condition: p99 >2x in >=2 pairs, CPU/ok >+5% or RPS <-5% in >=3 pairs",
            "Any errors or F trial with E p99 >10 ms or (errors + missed)*1000 > planned requires review",
            "Auxiliary comparisons are diagnostic only and never pooled with main",
        ],
    }


def reference():
    """The frozen origin uses the original two Cargo files even after migration."""
    prev = json.loads((HERE / "results/m20/manifest.json").read_bytes())
    ref = json.loads((HERE / "results/m22/final.plan.json").read_bytes())["meta"]
    inputs = dict(ref["env"]["inputs"])
    require(all(inputs[k] == v for k, v in prev["inputs"].items()), "M20/22 drift")
    # M22.5 replaces the scheduling script, not the driver or sample path.
    del inputs["m22_perf.py"]
    return inputs, ref


def source(name):
    if name == "main.go":
        return HERE / "m10load/main.go"
    if name in ORIGIN:
        return HERE / "rust-origin" / ("src" if name == "main.rs" else "") / name
    return HERE / name


def check_reference(meta):
    inputs, ref = reference()
    env = meta["env"]
    require(
        all(env["inputs"][k] == v for k, v in inputs.items())
        and meta["origin_base"] == {k: inputs[k] for k in ORIGIN}
        and meta["base_sha"] == BASE_SHA,
        "measurement tool or reference origin changed",
    )
    require(
        env["executable"]["caddy"] == ref["env"]["executable"]["caddy"],
        "unexpected reference Caddy",
    )
    require(
        len(meta["layout"]["product"]) == 2
        and len(meta["layout"]["origin"]) == 2
        and len(meta["layout"]["client"]) == 4,
        "M22 CPU layout",
    )

    # The sole environment-specific value in a normalized profile is the cert path.
    def template(root, value):
        return value["kubio.toml"].replace(
            str(Path(root).parent / "m8-certs"), "$CERTS"
        )

    expected = template(ref["paths"]["driver"], ref["templates"]["X"])
    require(
        all(
            set(t) == {"kubio.toml"}
            and template(meta["paths"]["driver"], t) == expected
            for t in meta["templates"].values()
        ),
        "different proxy configuration",
    )


def link_main(out, meta):
    """The auxiliary arm must use the same A/X and test fixtures."""
    main = out.with_name("main.json")
    d = json.loads(main.read_bytes())
    wall = float(main.with_suffix(".time").read_text())
    old = d["meta"]
    require(
        d["schema"] == SCHEMA
        and d["complete"]
        and d["cfg"] == plan("main")
        and 0 < d["elapsed_s"] <= wall + 0.01 <= BUDGET["main"] + 0.01
        and [r["job"] for r in d["rows"]] == d["cfg"]["jobs"],
        "complete main stage required",
    )
    require(
        all(old[k] == meta[k] for k in ("layout", "boot", "certs", "base_sha"))
        and old["env"]["inputs"] == meta["env"]["inputs"]
        and all(
            meta["env"]["executable"][k] == v
            for k, v in old["env"]["executable"].items()
        )
        and all(meta["paths"][k] == v for k, v in old["paths"].items()),
        "main/aux fixture changed",
    )
    return products.digest(main)


def prepare(out, cfg):
    root = work()
    certs = root / "m8-certs"
    require((certs / "leaf.key").is_file(), "prepare disposable test certificates")
    require("M22_LEDGER" not in os.environ, "unexpected ledger environment")
    arms = "AX" if cfg["stage"] == "main" else "ARX"
    bins = {a: root / ("kubio-" + a) for a in arms}
    bins.update(
        driver=root / "m22load", rust=root / "origin20-target/release/rust-origin"
    )
    require(all(p.resolve() == p for p in bins.values()), "use direct executable paths")
    layout = topology()
    inputs, _ = reference()
    base = root / "base-src"
    origin = {k: base / source(k).relative_to(HERE.parent) for k in sorted(ORIGIN)}
    sources = [origin[name] if name in ORIGIN else source(name) for name in inputs]
    sources.extend(
        HERE / p
        for p in (
            "m22_5_perf.py",
            "m22_5_report.py",
            "m21_perf_report.py",
            "m22_report.py",
        )
    )
    env = environment(
        {**bins, "caddy": products.binary("caddy")}, layout["allowed"], sources
    )
    require(
        len({env["executable"][a]["sha256"] for a in arms}) == len(arms), "same binary"
    )
    require(
        products.digest(source("main.rs")) == inputs["main.rs"], "origin code drift"
    )
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        directory = Path(tmp)
        _, files = configure("K", directory, 18080, 18443, 19000, certs, bins["A"])
        template = normalized(files, directory, 18080, 18443, 19000)
    meta = {
        "base_sha": BASE_SHA,
        "origin_base": {k: products.digest(v) for k, v in origin.items()},
        "origin_live": {k: products.digest(source(k)) for k in sorted(ORIGIN)},
        "env": env,
        "layout": layout,
        "paths": {a: str(p) for a, p in bins.items()},
        "templates": dict.fromkeys(arms, template),
        "certs": {p: products.digest(certs / p) for p in ("ca.pem", "leaf.pem")},
        "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
    }
    check_reference(meta)
    if cfg["stage"] == "aux":
        meta["main_sha256"] = link_main(out, meta)
    return {"schema": SCHEMA, "cfg": cfg, "meta": meta}, bins


def one_trial(out, i, row, cfg, bins, meta):
    with tempfile.TemporaryDirectory(dir=work(), prefix="m22_5.") as tmp:
        folder = Path(tmp)
        if row["job"]["ledger"]:
            os.environ["M22_LEDGER"] = "ledger.bin"
        try:
            trial(folder, row, cfg, bins, meta)
        finally:
            os.environ.pop("M22_LEDGER", None)
        if row["job"]["ledger"]:
            dest = out.with_name(f"{out.stem}-{i:02}.bin.gz")
            raw = (folder / "ledger.bin").read_bytes()
            with dest.open("xb") as f:
                f.write(gzip.compress(raw, compresslevel=1, mtime=0))
            row["ledger"] = {"name": dest.name, "sha256": products.digest(dest)}


def run(out, cfg, dry):
    start = time.monotonic()
    seal = out.with_suffix(".plan.json")
    require(
        out.name == cfg["stage"] + ".json"
        and not out.exists()
        and not any(out.parent.glob(f"{out.stem}-*.bin.gz")),
        "fresh main.json or aux.json required",
    )
    spec, bins = prepare(out, cfg)
    if dry:
        require(not seal.exists(), "already sealed")
        checkpoint(seal, spec)
        print(json.dumps(cfg, indent=2))
        return
    require(json.loads(seal.read_bytes()) == spec, "dry-run missing or inputs changed")
    data = {**spec, "complete": False, "rows": [], "started_utc": stamp()}

    def elapsed():
        return time.monotonic() - start

    cutoff = cfg["budget"] - cfg["reserve_s"]
    require(elapsed() < cutoff, "preparation timeout")
    old = signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, cutoff - elapsed())
        for i, job in enumerate(cfg["jobs"], 1):
            require(
                elapsed() + cfg["warmup"] + cfg["duration"] < cutoff, "time exhausted"
            )
            row = {
                "job": job,
                "start_s": elapsed(),
                "started_utc": stamp(),
                "load": os.getloadavg(),
            }
            data["rows"].append(row)
            one_trial(out, i, row, cfg, bins, spec["meta"])
            row["elapsed_s"] = elapsed() - row["start_s"]
            row["digest"] = fingerprint(row)
            persist(out, data)
            m = row["metrics"]
            print(
                i,
                job["case"],
                job["arm"],
                m["ok"],
                m["errors"],
                m["missed"],
                m["p99_ms"],
                flush=True,
            )
        data["complete"] = True
    except BaseException as error:
        data["interrupted"] = repr(error)
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        data.update(elapsed_s=elapsed(), end_utc=stamp())
        persist(out, data)
    require(elapsed() <= cfg["budget"], "budget")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=BUDGET)
    parser.add_argument("out", type=Path)
    parser.add_argument("--cases", help="auxiliary condition(s), e.g. H, HW or HF")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    with exclusive():
        run(args.out.resolve(), plan(args.stage, args.cases), args.dry_run)
