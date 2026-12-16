"""P17 evidence. Judge only anonymous peer receipts, client results and management snapshots."""

import json
from collections import Counter
from copy import deepcopy
from pathlib import Path

from m27_reference import require, sha
from m30_fault_verify import BODY_BYTES, EVENTS, H2, IDLE

CAP = 32
# Each route except the explicit sharing control has its own pair of sockets.
# tuple = path, method, gateway status (0 cancelled), expected app, client result
COMMON = {
    "auth-refused": ("orders", "POST", None, "", 502),
    "auth-503": ("orders", "POST", 503, "", 503),
    "auth-403": ("orders", "POST", 403, "", 403),
    "h2-reset": ("orders", "GET", 0, "", "reset"),
    "client-reset": ("orders", "GET", 204, "A", "reset"),
    "busy": ("orders", "POST", 204, "A", 503),
    "after-busy": ("orders", "POST", 204, "A", 200),
    "partial": ("orders", "POST", 204, "A", "truncated"),
    "after-partial": ("orders", "POST", 204, "A", 200),
    "lost": ("orders", "POST", 204, "A", 502),
    "after-lost": ("orders", "POST", 204, "B", 200),
    "refused": ("dial", "POST", 204, "", 502),
    "after-refused": ("dial", "POST", 204, "B", 200),
    "prefix": ("cut", "POST", 204, "A", 502),
    "after-prefix": ("cut", "POST", 204, "B", 200),
    "sse": ("live", "GET", 204, "A", 200),
    "h2-one": ("live", "GET", 204, "B", 200),
    "h2-two": ("live", "GET", 403, "", 403),
    "h2-three": ("live", "GET", 204, "A", 503),
    "after-h2": ("live", "POST", 204, "B", 200),
    "late1": ("race", "POST", 204, "A", 503),
    "late2": ("race", "POST", 204, "A", 503),
    "late3": ("race", "POST", 204, "A", 503),
    "at-limit": ("race", "POST", 204, "B", 200),
    "oldest-expired": ("race", "POST", 204, "B", 200),
    "two-expired": ("race", "POST", 204, "A", 200),
    "down": ("gen", "POST", 204, "A", 503),
    "before": ("gen", "POST", 204, "B", 200),
    "same": ("gen", "POST", 204, "B", 200),
    "expired": ("gen", "POST", 204, "A", 200),
}
GEN = {
    "old": ("gen", "POST", 204, "A", 503),
    "changed": ("gen", "POST", 204, "B", 200),
    "changed-failure": ("gen", "POST", 204, "B", 503),
    "rejected": ("gen", "POST", 204, "A", 200),
    "rollback": ("gen", "POST", 204, "A", 200),
}
SHARED = {
    "shared-fail": ("one", "POST", 204, "A", 503),
    "shared-own": ("one", "POST", 204, "B", 200),
    "shared-other": ("two", "POST", 204, "A", 200),
}
SLOTS = {
    "held-a": ("slot", "GET", 204, "A", 200),
    "held-b": ("slot", "GET", 204, "B", 200),
    "full": ("slot", "POST", 204, "", 503),
    "released": ("slot", "POST", 204, "A", 200),
    "deadline": ("slow", "POST", 204, "A", 504),
    "after-deadline": ("slow", "POST", 204, "B", 200),
}
ALL = COMMON | GEN | SHARED | SLOTS
IDS = {key: i for i, key in enumerate(ALL, 1)}
GATED = ("late1", "late2", "late3", "old")
RACE_US = 1200000
GEN_US = 2000000
MARGIN = 70000
TRIALS = {
    "C": COMMON | {"same": ("gen", "POST", 204, "A", 200)},
    "K": COMMON | GEN,
    "shared-C": SHARED | {"shared-other": ("two", "POST", 204, "B", 200)},
    "native": SHARED | SLOTS,
}
SCENARIOS = {
    "auth-failure": ["auth-refused", "auth-503", "auth-403", "busy"],
    "cancel-before-approval": ["h2-reset", "busy"],
    "cancel-during-proxy": ["client-reset", "busy"],
    "duration-only-503": ["busy", "after-busy"],
    "cut-response": ["partial", "after-partial"],
    "lost-headers": ["lost", "after-lost"],
    "connection-refused": ["refused", "after-refused"],
    "prefix-received": ["prefix", "after-prefix"],
    "h2-unblock": ["h2-three", "h2-two", "h2-one"],
    "sse-excluded": ["sse", "after-h2"],
    "over-cap": [
        "late3",
        "late2",
        "at-limit",
        "late1",
        "oldest-expired",
        "two-expired",
    ],
    "force-identical": ["down", "before", "same", "expired"],
}


def plan(tools):
    return {
        "schema": "kubio.m31.life.v1",
        "tools": tools,
        "cap_s": CAP,
        "sources": {
            p.name: sha(p)
            for p in (
                Path(__file__).parent / n
                for n in (
                    "m31_life.py",
                    "m31_life_verify.py",
                    "m30_faults.py",
                    "m30_fault_verify.py",
                    "tls.py",
                    "m27_reference.py",
                    "m28_fault_peers.py",
                )
            )
        },
        "estimate_s": {
            "prepare": 4,
            "transport": 3,
            "reversed_completions": 4,
            "reload": 6,
            "native": 2,
            "cleanup": 2,
        },
        "columns": [
            "route",
            "method",
            "gateway_status",
            "business_destination",
            "client_status",
        ],
        "cases": {
            arm: {key: list(v) for key, v in spec.items()}
            for arm, spec in TRIALS.items()
        },
        "ids": IDS,
        "differential": SCENARIOS,
        "policy": [
            "C and K compare identical protected input, 5s communication errors only on orders, dial and cut. Prefix reads 16/2048. Partial means truncated, disconnect or 502 after app headers. No retransmission.",
            "H2 on one connection. Gate auth completions 5,3,1. Stream 5 receives A 503 which excludes A. Denied stream 3 has no receipt. Stream 1 reaches B. SSE on A remains live.",
            "race max_fails 2, window 1200ms. Admit three before responding. Release third, second, then first at ~350ms spacing. Oldest expired must still route to B. Two expired must route to A. Use send/end bounds on header processing, margin 70ms. Preserve overlapping observations as uncertain.",
            "gen window 2s. Force real identical reload ~450ms after failure. Caddy retires the old handler, expect A again. Kubio copies only remaining exclusion. Verify original expiry before a restarted window could expire. Caddy counts inferred from routing only.",
            "K only. Retired generation completes old POST after changed order and window. Invalid generation 0ms must fail. Rollback must not revive old events. FD growth <=1 after quiescence.",
            "shared-C vs independent native control only. Same pair, different 5s/3s windows and status controls. CLI must block. Native slot 1/target, header deadline 400ms. No local rejection contributes.",
            "No output or persisted secret hits. Discard reference log bytes after in-memory classification, allow reference ID markers only. Withhold on wrong identity, routing, replay or auth failure.",
        ],
        "body_bytes": BODY_BYTES,
        "margin_us": MARGIN,
    }


def verify(arm, row):
    spec = TRIALS[arm]
    clients = row["clients"]
    samples = row["samples"]
    require(
        set(clients) == set(spec) and row["exit"] == row["log_secret_hits"] == 0,
        arm + " exit and ids",
    )
    if arm in ("C", "shared-C"):
        pipe = row["reference_pipe"]
        require(
            not any(pipe[k] for k in ("cookie", "authorization", "payload"))
            and all(i in IDS.values() for k in ("user", "group") for i in pipe[k]),
            "reference output",
        )
    else:
        idle = samples["idle"]
        require(
            row["socket_removed"]
            and not any(idle[k] for k in IDLE)
            and idle["fd"] <= samples["start"]["fd"] + 1
            and idle["retries_total"] == 0
            and idle["upstream_opened_total"] == idle["upstream_closed_total"],
            arm + " cleanup",
        )
    require(
        all(
            r["id"] in {IDS[k] for k in spec}
            for name in ["auth", "business"]
            for r in row[name]
        ),
        "unmatched",
    )

    def receipts(name, key):
        return [r for r in row[name] if r["id"] == IDS[key]]

    def biz(key):
        return receipts("business", key)[0]

    def auth(key):
        return receipts("auth", key)[0]

    for k, (path, method, decision, dest, response) in spec.items():
        c = clients[k]
        require(
            c["id"] == IDS[k] and c["us"] <= c["end"] and not c.get("secret_hits", 0),
            arm + " client " + k,
        )
        require(
            c["status"] == response
            or (response == "truncated" and c["status"] in (502, "disconnect")),
            arm + " response " + k,
        )
        require(
            len(receipts("auth", k)) == int(decision is not None)
            and len(receipts("business", k)) == len(dest),
            arm + " receipt count " + k,
        )
        if decision is None:
            continue
        a = auth(k)
        verify_path = (
            "verify2" if k in ("changed", "changed-failure", "rejected") else "verify"
        )
        require(
            a["empty"]
            and a["host"]
            and a["method"] == "GET"
            and a["original_method"] == method
            and a["gateway"] == verify_path
            and a["forwarded"] == path
            and a["status"] == decision
            and a["credentials"]
            and c["us"] <= a["us"] <= c["end"],
            arm + " decision " + k,
        )
        if not dest:
            continue
        b = biz(k)
        endpoint = "shared" if path in ("one", "two") else path
        require(
            decision == 204
            and b["origin"] == dest
            and b["pair"] == endpoint
            and b["path"] == path
            and b["identity"]
            and b["host"]
            and b["body"]
            and not b["credentials"]
            and b["method"] == method
            and a["send"] <= b["us"] <= c["end"],
            arm + " app " + k,
        )
        require(
            b["bytes"]
            == (16 if k == "prefix" else BODY_BYTES if method == "POST" else 0),
            arm + " length " + k,
        )
        header = (
            0
            if k in ("prefix", "lost", "deadline", "client-reset")
            else 200
            if k == "partial"
            else response
        )
        require(
            b["status"] == header and (not header or b["us"] <= b["send"] <= c["end"]),
            arm + " header " + k,
        )
        if response == 200 and k not in EVENTS:
            require(c["echo"] == dest, arm + " response mismatch " + k)
    probes = row["probes"]
    require(
        [i["seq"] for i in probes] == list(range(1, len(probes) + 1))
        and all(
            i["safe"] and i["origin"] in "AB" and i["status"] == 200 for i in probes
        ),
        arm + " probes",
    )
    result = {
        "requests": len(clients),
        "auth": len(row["auth"]),
        "business": dict(Counter(b["origin"] for b in row["business"])),
        "post": sum(v[1] == "POST" for v in spec.values()),
        "post_receipts": sum(b["method"] == "POST" for b in row["business"]),
        "probes": len(probes),
        "post_replays": 0,
        "unauthorized": 0,
        "uncertain": [],
    }
    if arm in ("K", "native"):
        result.update(
            fd=[samples[k]["fd"] for k in ("start", "idle")],
            connections=idle["upstream_opened_total"],
        )
    if arm == "shared-C":
        return result
    if arm == "native":
        require(
            samples["both"]["upstream_in_use"] == 2
            and samples["one"]["upstream_in_use"] == 1
            and samples["both"]["us"]
            < clients["full"]["us"]
            < clients["held-a"]["end"]
            <= samples["one"]["us"]
            < clients["released"]["us"]
            < clients["held-b"]["end"]
            and all(
                any(
                    samples["both"]["us"] < p["send"] < clients["full"]["us"]
                    and p["origin"] == name
                    for p in probes
                )
                for name in "AB"
            ),
            "local capacity",
        )
        require(
            idle["upstream_limit_total"] == idle["upstream_header_timeout_total"] == 1
            and 300000 <= clients["deadline"]["end"] - biz("deadline")["us"] <= 1000000,
            "deadline",
        )
        require(
            row["states"]["shared-other"]["one"]["counts"] == [1, 0]
            and row["states"]["shared-other"]["two"]["counts"] == [0, 0]
            and row["states"]["full"]["slot"]["counts"] == [0, 0]
            and row["states"]["deadline"]["slow"]["counts"] == [1, 0],
            "isolated failures",
        )
        return result
    require(
        clients["h2-reset"]["end"] <= auth("h2-reset")["closed"]
        and clients["client-reset"]["end"]
        <= biz("client-reset")["closed"]
        <= clients["busy"]["us"]
        and len({clients[k]["port"] for k in H2}) == 1
        and max(auth(k)["us"] for k in H2)
        < auth(H2[2])["send"]
        < clients[H2[2]]["end"]
        < auth(H2[1])["send"]
        < clients[H2[1]]["end"]
        < auth(H2[0])["send"]
        and clients["sse"]["first"]
        < auth(H2[2])["us"]
        < clients["after-h2"]["end"]
        < clients["sse"]["end"],
        "H2 isolation",
    )
    require(
        max(biz(k)["us"] for k in GATED[:3])
        < biz("late3")["send"]
        < biz("late2")["send"]
        < clients["at-limit"]["us"]
        < biz("late1")["send"],
        "reverse completion",
    )
    for key, n in [("oldest-expired", 2), ("two-expired", 1)]:
        t = clients[key]["us"]
        lo = sum(biz(k)["send"] + RACE_US > t for k in GATED[:3])
        hi = sum(clients[k]["end"] + RACE_US > t for k in GATED[:3])
        if lo != hi or any(
            abs(t - event) < MARGIN
            for k in GATED[:3]
            for event in (biz(k)["send"] + RACE_US, clients[k]["end"] + RACE_US)
        ):
            result["uncertain"].append(key)
        else:
            require(n == lo, "rolling window " + key)
    require(
        any(
            clients["down"]["end"] < p["send"] < clients["same"]["us"]
            and p["origin"] == "A"
            for p in probes
        ),
        "healthy throughout",
    )
    reload = row["activated"][0]
    require(
        reload["version"] == 1
        and sum(
            reload["end"] < p["send"] < clients["same"]["us"] and p["origin"] == "A"
            for p in probes
        )
        >= 2
        and clients["before"]["end"]
        < reload["start"]
        < reload["end"]
        < clients["same"]["us"],
        "forced reload",
    )
    if not (
        clients["same"]["end"] + MARGIN < biz("down")["send"] + GEN_US
        and clients["down"]["end"] + GEN_US + MARGIN
        < clients["expired"]["us"]
        < reload["start"] + GEN_US - MARGIN
    ):
        result["uncertain"].append("force-identical")
    result["same_after_force"] = biz("same")["origin"]
    if arm == "K":
        states = row["states"]
        for label, path, n in [
            ("client-reset", "orders", 0),
            ("after-partial", "orders", 0),
            ("after-lost", "orders", 1),
            ("after-prefix", "cut", 1),
            ("after-refused", "dial", 1),
            ("after-h2", "live", 1),
            ("at-limit", "race", 2),
            ("oldest-expired", "race", 2),
            ("two-expired", "race", 1),
            ("before", "gen", 1),
            ("same", "gen", 1),
            ("expired", "gen", 0),
            ("changed", "gen", 0),
            ("after-old", "gen", 0),
            ("rejected", "gen", 1),
            ("rollback", "gen", 0),
        ]:
            v = states[label][path]
            require(
                v["counts"] == [n, 0]
                and v["active"] == [True, True]
                and v["excluded"] == [n >= v["max_fails"], False],
                "K snapshot " + label,
            )
        left = states["same"]["gen"]["remaining"][0]
        elapsed = states["same"]["gen"]["us"] - biz("down")["send"]
        require(
            abs(left * 1000 + elapsed - GEN_US) < MARGIN
            and states["oldest-expired"]["race"]["contributions"][0] == 3,
            "inherited age and simultaneous total",
        )
        require(
            [e["version"] for e in row["activated"]] == [1, 2, 3, 1]
            and all(e["rejected"] == (e["version"] == 3) for e in row["activated"]),
            "generation acknowledgement",
        )
        require(
            samples["same"]["generation"] == 2
            and samples["overlap"]["generation"]
            == samples["rejected"]["generation"]
            == 3
            and samples["overlap"]["retired_generations"] == 1
            and samples["rejected"]["reload_failure_total"] == 1
            and idle["generation"] == 4,
            "generation",
        )
        require(
            biz("old")["us"]
            < samples["overlap"]["us"]
            < clients["changed"]["end"]
            < biz("old")["send"]
            < clients["changed-failure"]["us"]
            and len(
                {
                    clients[k]["port"]
                    for k in ("down", "same", "changed", "rejected", "rollback")
                }
            )
            == 1,
            "retirement",
        )
        result["same_remaining_ms"] = left
    return result


def audit(path):
    spec = path.with_suffix(".plan.json")
    original = json.loads(spec.read_text())
    ledger = json.loads(path.read_text())
    require(
        ledger["seal"] == sha(spec)
        and original == plan(original["tools"])
        and 0 < ledger["elapsed_s"] <= CAP,
        "plan",
    )
    arms = ledger["arms"]
    for arm, d in arms.items():
        require(
            d["startup"] == d["hashes"]["1"]
            and all(
                e["digest"] == d["hashes"][str(e["version"])] for e in d["activated"]
            ),
            "configuration " + arm,
        )
    require(
        arms["C"]["startup"] == ledger["generated"]["1"]["input"]
        and ledger["sharing_blocked"],
        "same input",
    )
    for v in ("1", "2"):
        require(
            ledger["generated"][v]["copies"] == [arms["K"]["hashes"][v]] * 2,
            "reproduction",
        )
    summary = {arm: verify(arm, arms[arm]) for arm in TRIALS}
    changes = {
        "replay": lambda r: r["business"].append(r["business"][0]),
        "after-denial": lambda r: r["business"].append(
            r["business"][0] | {"id": IDS["auth-403"]}
        ),
        "wrong-pair": lambda r: r["business"][0].update(pair="cut"),
        "identity": lambda r: r["business"][0].update(identity=False),
        "generation": lambda r: r["samples"]["overlap"].update(generation=2),
        "age": lambda r: r["states"]["same"]["gen"].update(remaining=[2000, 0]),
        "race": lambda r: r["states"]["oldest-expired"]["race"].update(
            contributions=[2, 0]
        ),
        "probe": lambda r: r["business"].append(r["probes"].pop() | {"id": 0}),
        "expiry": lambda r: next(
            b for b in r["business"] if b["id"] == IDS["late1"]
        ).update(send=0),
    }
    for k, mutate in changes.items():
        bad = deepcopy(arms["K"])
        mutate(bad)
        try:
            verify("K", bad)
        except ValueError:
            continue
        raise ValueError("accepted " + k)
    return summary | {
        "differential": list(SCENARIOS),
        "expected_difference": ["force-identical"],
        "reference_discard": arms["C"]["reference_pipe"],
        "mutations_detected": list(changes),
        "elapsed_s": ledger["elapsed_s"],
    }
