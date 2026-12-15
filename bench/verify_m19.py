"""Replay M19 offline, optionally checking an unpacked M20 release directory."""

import argparse
import csv
import json
from pathlib import Path

from experiment import digest
from m8 import HERE
from m8_report import require
from m15 import sources
from m17_report import read
from m19 import PREV, replay

ROOT = HERE / "results/m19"


def verify(bundle=None, samples=None):
    def load(name):
        return read(ROOT / (name + ".json"))

    fixed = load("inputs")
    old = read(HERE / "results/m18/applied.json")
    require(sources(HERE.parent) == fixed["product"] == old["sources"], "M18 product drift")
    require(
        load("rules")["criteria"] == digest(HERE.parent / "docs/Kubio_M19_Codex_Prompt.md"),
        "decision criteria drift",
    )
    results = {phase: load(phase + "-summary") for phase in PREV}
    # replay recurses through the full chain including all summaries except the last one.
    require(replay(ROOT / "follow.json") == results["follow"], "invalid final summary")
    meta = load("smoke")["meta"]
    for name, expected in meta["inputs"].items():
        if name in ("leaf.pem", "ca.pem"):
            continue
        path = HERE / name
        if name.startswith("../scripts/release"):
            path = ROOT / "scored-tools" / (path.name + ".txt")
        require(digest(path) == expected, "stale measurement input " + name)
    for phase in ("screen", "primary", "follow"):
        actual = load(phase)["meta"]
        for key in (
            "layout",
            "inputs",
            "production_sha256",
            "git",
            "go",
            "rust",
            "python",
            "platform",
            "openssl",
        ):
            require(meta[key] == actual[key], "changed " + key)
        require(
            all(actual["executable"][k] == e for k, e in meta["executable"].items()), "build drift"
        )
    require(
        all(v["passed"] for v in results.values())
        and results["follow"]["full_follow"]
        and results["screen"]["selected"] == "P",
        "failed numerical gate",
    )
    require(
        load("P")["target_options"] == load("I")["target_options"] == load("L")["target_options"]
        and not load("P")["kubio_warnings"],
        "PGO flag mismatch or missing Kubio profile",
    )
    product = load("m20")
    for name, arm in [("general", "A"), ("pgo", "P")]:
        record, rebuilt = load(arm), load(arm + "-rebuild")
        info = product["files"][name]
        require(
            record["inputs"] == rebuilt["inputs"] == fixed
            and record["sha256"] == rebuilt["sha256"] == info["sha256"]
            and info["arm"] == arm
            and record["bytes"] == info["bytes"],
            "rebuild",
        )
        if arm == "P":
            require(
                record["profile_sha256"]
                == rebuilt["profile_sha256"]
                == load("profile")["profile_sha256"]
                and record["manifest"] == rebuilt["manifest"],
                "rebuild inputs",
            )
        fixed_build = load("fixed-" + arm)
        imported = load("import-" + arm)
        require(
            fixed_build["sha256"] == info["sha256"]
            and imported["inputs"] == fixed_build["inputs"] == fixed,
            "clean rebuild drift",
        )
        if arm == "P":
            require(
                imported["profile_sha256"]
                == fixed_build["profile_sha256"]
                == record["profile_sha256"],
                "changed import",
            )
    if bundle:
        require(read(bundle / "manifest.json") == product, "package")
        for line in (ROOT / "m20.sha256").read_text().splitlines():
            expected, name = line.split("  ", 1)
            require(digest(bundle / name) == expected, "packaged file " + name)
    limits = load("rules")["limits"]
    elapsed = {phase: float((ROOT / (phase + ".time")).read_text()) for phase in limits}
    elapsed["smoke"] += float((ROOT / "post.time").read_text())
    require(
        all(0 < t <= limits[p] for p, t in elapsed.items()) and sum(elapsed.values()) <= 330,
        "load budget",
    )
    if samples:
        rows = [dict(phase=p, **s) for p, r in results.items() for s in r.get("samples", [])]
        writer = csv.DictWriter(samples, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    return dict(
        general="A",
        optional="P",
        sha256={k: load(k)["sha256"] for k in "AP"},
        profile=load("profile")["profile_sha256"],
        load_s=elapsed,
        total_s=round(sum(elapsed.values()), 3),
        review=results["primary"]["resource_review"],
        h2x1_spikes=results["follow"]["cases"]["h2x1"]["spikes"],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--samples", type=argparse.FileType("x"))
    args = parser.parse_args()
    print(json.dumps(verify(args.bundle, args.samples), indent=2))
