"""Repeat M25 stability test, separating scheduling from counting by replay."""

import hashlib
from unittest.mock import patch

import m24_deadline
import m24_deadline_audit
import m25_overlap as previous
import m26_model
from m25_trial import trial
from m26_model import model, require

BASE = previous.config
ARMS = ["C1", "K1", "X1", "C3", "K3", "X3"]
PLAN = {
    **previous.PLAN,
    "variants": ARMS,
    "cap_s": 86,
    "estimate_s": {"setup": 4, "exercise": 62, "cleanup": 4},
    "order": "A only, same slow+back outcomes. Local monotonic TCP accept as start proxy, also RX; header write or first peer EOF as completion proxy. No internal proxy timestamps.",
    "range": "Exact min/max re-exclusions over permutations of uncertain outcomes in the overlap band after the first exclusion, before the stable success tail. Preserve known prefix/suffix. A sensitivity analysis, not internal ordering.",
    "counting": "K omitted, X caddy_2_11_9 explicit, both use the identical Kubio executable. C is never forced to match M25 event counts.",
}


def cumulative(arm, ports, passes):
    text = BASE(arm, ports, passes)
    if arm == "X":
        text = text.replace(
            'health_path = "/health"',
            'health_counting = "caddy_2_11_9"\nhealth_path = "/health"',
        )
        require("caddy_2_11_9" in text, "injection")
    return text


async def run(servers, runs):
    # The previous harness calls its Kubio process X. Here K and X are the
    # default and opted-in arms of the same binary. Preserve partial evidence.
    native = {}
    try:
        await previous.run(servers, native)
    finally:
        runs.update({k.replace("X", "K"): v for k, v in native.items()})
    with patch.object(previous, "config", cumulative):
        await previous.run({"X": servers["X"]}, runs)
    for v in runs.values():
        v["config_sha256"] = hashlib.sha256(v["config"].encode()).hexdigest()


def ordered(rows, key, passes):
    ordered_rows = sorted(rows, key=lambda p: (p[key], p["probe_id"]))
    seq = "".join("S" if "header_us" in p else "F" for p in ordered_rows)
    result = {"ids": [p["probe_id"] for p in ordered_rows], "outcomes": seq}
    for policy in "KX":
        steps = model(seq, passes, 1, True, policy)
        transitions = [
            i if s["up"] else -i for i, s in enumerate(steps, 1) if s["transition"]
        ]
        require(transitions and transitions[0] == -1 and steps[-1]["up"], "episode")
        result[policy] = {
            "transitions": transitions,
            "re_exclusions": len(transitions) // 2 - 1,
        }
    return result


def replay(data, index, passes):
    slow, back = f"slow{index}", f"back{index}"
    start = data["phases"][back]["us"]
    end = data["snapshots"][back]["us"]
    rows = [
        p
        for p in data["origins"]
        if not p["id"]
        and p["target"] == "A"
        and p["phase"] in (slow, back)
        and p["completion_us"] <= end
    ]
    require(
        all(
            (p["phase"] == slow and "peer_close_us" in p and "header_us" not in p)
            or (p["phase"] == back and p["status"] == 200)
            for p in rows
        ),
        "binary results",
    )
    orders = {
        key: ordered(rows, key, passes)
        for key in ("accept_us", "rx_us", "completion_us")
    }
    for order in orders.values():
        require(set(order["ids"]) == set(orders["rx_us"]["ids"]), "same set")
    # Envelope assumption: outcomes observed before reset remain a failed
    # prefix. Only reorder remaining failed probes with the fast successes
    # before the previous harness's quiet-window cutoff. The remaining
    # successes are reserved to guarantee final recovery.
    cutoff = data["phases"][back]["cutoff_us"]
    pending = [p for p in rows if start <= p["completion_us"] <= cutoff]
    f = sum(p["phase"] == slow for p in pending)
    s = len(pending) - f
    require(
        any(p["completion_us"] < start for p in rows)
        and sum(p["completion_us"] > cutoff for p in rows) >= passes,
        "bounds",
    )
    # Fails=1. Each re-exclusion consumes >=passes successes and one
    # failure; (S^passes F)^k attains the bound, all F first attains zero.
    bounds = [0, min(f, s // passes)]
    users = {}
    for label in (back + "-first", back):
        requests = [p for p in data["clients"] if p["label"] == label]
        ids = {p["id"] for p in requests if p["target"] == "A"}
        arrivals = [p["rx_us"] - start for p in data["origins"] if p["id"] in ids]
        users[label] = {
            "A_rx_ms": min(arrivals) / 1000 if arrivals else None,
            "targets": "".join(p["target"] for p in requests),
        }
    return {
        "orders": orders,
        "ambiguous": {"slow": f, "fast": s, "both_policies_range": bounds},
        "users": users,
    }


def audit(runs):
    require(set(runs) == set(ARMS), "arms")
    reports = {}
    for policy in "KX":
        group = {
            ("X" if k[0] == policy else "C") + k[1]: v
            for k, v in runs.items()
            if k[0] in ("C", policy)
        }
        with patch.object(previous, "config", BASE if policy == "K" else cumulative):
            results = previous.audit(group)
        for k, summary in results.items():
            key = k.replace("X", policy)
            if key in reports:
                continue
            data = runs[key]
            require(
                data["config_sha256"]
                == hashlib.sha256(data["config"].encode()).hexdigest(),
                "config",
            )
            reports[key] = {
                "observed": summary,
                "replays": [replay(data, i, int(k[1])) for i in range(1, 4)],
            }
    return reports


if __name__ == "__main__":
    trial(
        [
            __file__,
            previous.__file__,
            m24_deadline.__file__,
            m24_deadline_audit.__file__,
            m26_model.__file__,
        ],
        PLAN,
        run,
        audit,
        compare=True,
    )
