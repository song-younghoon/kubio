"""Independent history oracle and M25 pre-implementation replay, no server imports."""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRIOR = ROOT / "bench/results/m25"


def require(condition, field):
    if not condition:
        raise ValueError(str(field))


def load(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def model(seq, passes, fails, up, policy):
    """Recompute from all results since last transition or just the suffix."""
    require(policy in ("K", "X") and set(seq) <= set("SF"), "oracle input")
    rows = []
    start = 0
    for end in range(1, len(seq) + 1):
        window = seq[start:end]
        good, bad = ("F", "S") if up else ("S", "F")
        count = window.count(good) if policy == "X" else len(window.rsplit(bad, 1)[-1])
        change = count == (fails if up else passes)
        if change:
            start = end
            up = not up
        rows.append(
            {"up": up, "progress": 0 if change else count, "transition": change}
        )
    return rows


def prior():
    plans = [load(PRIOR / f"serial-{arm}/serial.plan.json")["cases"] for arm in "cx"]
    require(plans[0] == plans[1] and len(plans[0]) == 11, "M25 plans")
    raw = {
        mode: load(PRIOR / f"serial-{arm}/serial.json")["cases"]
        for mode, arm in zip("KX", "xc", strict=True)
    }
    cases = {}
    for name, spec in plans[0].items():
        prefix = spec["precondition"]
        seq = prefix + spec["sequence"]
        case = cases[name] = {
            "sequence": seq,
            "setup": len(prefix),
            "passes": spec["passes"] or 1,
            "fails": spec["fails"] or 1,
            "origins": spec["origins"],
        }
        for mode, dataset in raw.items():
            recorded = dataset[name]
            probes = [
                r for r in recorded["origins"] if not r["id"] and r["target"] == "A"
            ]
            require(
                "".join({200: "S", 503: "F"}[r["status"]] for r in probes) == seq, name
            )
            expected = case[mode] = model(
                seq, case["passes"], case["fails"], True, mode
            )
            for i, row in enumerate(expected, 1):
                snap = recorded["snapshots"][str(i)]
                allowed = ({"A"} if row["up"] else set()) | (
                    {"B"} if spec["origins"] == 2 else set()
                )
                calls = [u for u in recorded["clients"] if u["label"] == str(i)]
                require(
                    len(calls) == 4 and snap["targets"][0][0] == row["up"],
                    (mode, name, i),
                )
                require({u["target"] for u in calls} == (allowed or {""}), name)
                for user in calls:
                    receipts = [
                        r["target"]
                        for r in recorded["origins"]
                        if r["id"] == user["id"]
                    ]
                    require(
                        receipts == ([user["target"]] if allowed else [])
                        and user["status"] == (200 if allowed else 503),
                        name,
                    )
    different = [
        name
        for name, case in cases.items()
        if [r["up"] for r in case["K"]] != [r["up"] for r in case["X"]]
    ]
    require(
        set(different) == {"fails2", "passes2", "fails3", "passes3", "both", "alone"},
        different,
    )
    require(sum(len(c["sequence"]) for c in cases.values()) == 63, "stages")
    return {
        "baseline": "041fd6ba7eeb90146e8e1c421dfabbdcfa103e49",
        "model_sha256": sha(Path(__file__)),
        "source_sha256": {k: sha(PRIOR / f"serial-{k}/serial.json") for k in "cx"},
        "different": different,
        "cases": cases,
        "acceptance": {
            "K": "all M25 default serial decisions",
            "X": "all C 2.11.9 serial eligibility sets, transitions, receipts",
            "model": "policies x 2 initial states x 16 thresholds x 256 paths x 8 steps, compare state/progress/transitions",
            "lifetime": "stale passes never restore, generation resets, cancellations ignored, resources return at rest",
            "cli": "default denies thresholds >1, explicit selection checked by new server; no bypass; real HEAD 204 original",
            "overlap": "50/500 ms, 3 cycles per arm, M25 stable window. Replay same outcomes by arrival and observed completion, no predicted wall time",
            "regression": "34 automatic, 12 mapped, HTTP 33, variants 14, default negative 67, I/O 9 separately",
        },
        "budget_s": {
            "serial": 60,
            "overlap": 90,
            "lifetime": 70,
            "services": 80,
            "reserve": 30,
        },
    }


if __name__ == "__main__":
    print(json.dumps(prior(), indent=2, sort_keys=True))
