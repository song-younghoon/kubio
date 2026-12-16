"""A receipt oracle for M30. No migration report or target-selection code is imported."""

import json
from collections import Counter
from copy import deepcopy
from pathlib import Path

import m22_streams
import m27_reference
import m28_fault_peers
from m27_reference import require, sha

import tls

CAP = 50
IDLE = [
    "active_requests",
    "upstream_in_use",
    "upstream_waiting",
    "active_probes",
    "retired_generations",
    "upstream_open_connections",
    "connections",
]
# route, method, gateway response, ordered origin receipts, HTTPS response.
# C starts unbound to traffic on the first-policy C/B route, then takes traffic.
PAIR = {
    "auth-refused": ("orders", "POST", None, "", 502),
    "refused": ("orders", "POST", 204, "", 502),
    "after-refused": ("orders", "POST", 204, "C", 200),
    "auth-401": ("orders", "POST", 401, "", 401),
    "auth-403": ("orders", "POST", 403, "", 403),
    "auth-302": ("orders", "POST", 302, "", 302),
    "auth-503": ("orders", "POST", 503, "", 503),
    "auth-drop": ("orders", "POST", 0, "", 502),
    "after-auth": ("orders", "POST", 204, "C", 200),
    "prefix": ("orders", "POST", 204, "C", 502),
    "after-prefix": ("orders", "POST", 204, "C", 200),
    "lost": ("orders", "POST", 204, "C", 502),
    "after-lost": ("orders", "POST", 204, "C", 200),
    "partial": ("orders", "POST", 204, "C", "truncated"),
    "after-partial": ("orders", "POST", 204, "C", 200),
    "busy": ("orders", "POST", 204, "C", 503),
    "after-busy": ("orders", "POST", 204, "C", 200),
    "slow-header": ("orders", "POST", 204, "C", 200),
    "h2-reset": ("mixed", "GET", 0, "", "reset"),
    "h2-one": ("mixed", "GET", 204, "?", 200),
    "h2-two": ("mixed", "GET", 403, "", 403),
    "h2-three": ("mixed", "GET", 204, "?", 200),
    "sse": ("live", "GET", 204, "A", 200),
    "ws": ("live", "GET", 204, "A", 101),
    "after-down": ("live", "POST", 204, "B", 200),
    "after-up": ("live", "POST", 204, "A", 200),
    "auth-late": ("orders", "POST", 0, "", 504),
    "after-late": ("orders", "POST", 204, "C", 200),
}
# Samples following faults are evidence for that fault, not independent scenarios.
GEN = {
    "down": ("live", "GET", 204, "B", 200),
    "same": ("live", "POST", 204, "B", 200),
    "overlap-sse": ("live", "GET", 204, "B", 200),
    "pending": ("live", "POST", 204, "B", 200),
    "changed": ("live", "POST", 204, "C", 200),
    "rejected": ("live", "POST", 204, "C", 200),
    "rollback": ("live", "POST", 204, "A", 200),
}
NATIVE = {
    "held-a": ("slot", "GET", 204, "A", 200),
    "held-b": ("slot", "GET", 204, "B", 200),
    "full": ("slot", "POST", 204, "", 503),
    "released": ("slot", "POST", 204, "A", 200),
    "get": ("get", "GET", 204, "AB", 200),
    "head": ("head", "HEAD", 204, "AB", 200),
    "options": ("options", "OPTIONS", 204, "AB", 200),
    "ws-drop": ("ws", "GET", 204, "A", 502),
    "post-drop": ("post", "POST", 204, "A", 502),
    "body-drop": ("body", "GET", 204, "A", 502),
    "five": ("five", "GET", 204, "A", 503),
    "passive": ("five", "GET", 204, "B", 200),
    "deadline": ("slow", "POST", 204, "A", 504),
}
ALL = PAIR | GEN | NATIVE
EVENTS = ("sse", "overlap-sse", "held-a", "held-b")
H2 = ("h2-one", "h2-two", "h2-three")
BODY_BYTES = 2048


def cases(arm):
    if arm == "N":
        return NATIVE
    if arm == "K":
        return PAIR | GEN
    return PAIR | {"auth-late": ("orders", "POST", 503, "", 503)}


def plan(tools):
    return {
        "schema": "m30-faults-1",
        "tools": tools,
        "sources": {
            p.name: sha(p)
            for p in [
                Path(__file__),
                Path(__file__).with_name("m30_faults.py"),
                *(
                    Path(m.__file__)
                    for m in (m22_streams, m27_reference, m28_fault_peers, tls)
                ),
            ]
        },
        "cap_s": CAP,
        "estimate_s": {
            "prepare": 4,
            "transport": 4,
            "parallel": 3,
            "late": 12,
            "generation": 4,
            "native": 4,
            "cleanup": 3,
        },
        "policy": [
            "Caddy log pipe is discarded after in-memory classification. No credential/body match, no raw logs persisted. Report any request identity fields at this boundary separately. Kubio logs must have zero matches.",
            "C Caddy and K migrated. N native Kubio. Stop on auth, replay or routing failure. Authorization first with empty GET. ID and body checked only in RAM.",
            "orders first C,B without active probes. Auth, then C are bound before listening. Interrupted responses may yield disconnect, truncated 200, or 502. Handler reads prefix 16 of 2048. Wait at least 200ms before slow headers.",
            "h2 mixed round_robin A,B. Concurrent auth GETs, release stream 5,3,1 in that order. '?' must be opposite target from other success.",
            "live first A,B. Exclude after two /ready failure sends and K status. Existing SSE and WS on A must remain usable while POST goes only to B. Two healthy probe sends before A returns.",
            "Gate late auth. Expect 5s K timeout 4.8..6s. C may wait for explicit 503 after 5.2s. No failover on authentication error.",
            "K only. Same reload inherits A exclusion. v2 moves live to C,B and changes route order. Held SSE and pending auth remain on B. Incompatible v3 grace refused. Roll back v1. FD growth <=1.",
            "Native first with one slot per target. Hold two streams, reject third, cancel A and reuse. Retries=1 on eligible methods only. Wait 400ms for response deadline (300..1000). Legacy passive 5xx exclusion shifts next request to B.",
        ],
        "columns": [
            "route",
            "method",
            "gateway_status_or_zero_if_no_reply",
            "business_receipts",
            "client_status",
        ],
        "requests": {k: {key: list(v) for key, v in cases(k).items()} for k in "CKN"},
        "ids": {k: i for i, k in enumerate(ALL, 1)},
        "body_bytes": BODY_BYTES,
    }


def verify(arm, row):
    spec = cases(arm)

    def group(source, key):
        return [entry for entry in row[source] if entry["id"] == key]

    require(row["exit"] == row["log_secret_hits"] == 0, arm + " exit")
    ids = {key: i for i, key in enumerate(ALL, 1) if key in spec}
    if arm == "C":
        pipe = row["reference_pipe"]
        require(
            not pipe["cookie"]
            and not pipe["authorization"]
            and not pipe["payload"]
            and all(i in ids.values() for i in pipe["user"] + pipe["group"]),
            "reference pipe",
        )
    clients = row["clients"]
    require(
        set(clients) == set(spec)
        and all(
            k["id"] in ids.values()
            for field in ["auth", "business"]
            for k in row[field]
        ),
        arm + " ids",
    )
    for key, (path, method, decision, dest, response) in spec.items():
        c = clients[key]
        i = ids[key]
        a = group("auth", i)
        apps = group("business", i)
        require(
            c["id"] == i and c["us"] <= c["end"] and not c.get("secret_hits", 0),
            "client " + key,
        )
        require(
            c["status"] == response
            or (response == "truncated" and c["status"] in (502, "disconnect")),
            arm + " status " + key,
        )
        require(
            len(a) == int(decision is not None) and len(apps) == len(dest),
            arm + " missing or duplicate " + key,
        )
        if not a:
            continue
        a = a[0]
        v2 = key in ("changed", "rejected")
        require(
            a["method"] == "GET"
            and a["status"] == decision
            and a["empty"]
            and a["credentials"]
            and a["host"]
            and a["forwarded"] == path
            and a["original_method"] == method
            and a["gateway"] == ("verify2" if v2 else "verify")
            and c["us"] <= a["us"] <= c["end"],
            arm + " auth " + key,
        )
        for d, b in zip(dest, apps, strict=True):
            require(
                (d == b["origin"] or (d == "?" and b["origin"] in ("A", "B")))
                and b["path"] == path
                and b["method"] == method
                and b["identity"]
                and b["host"]
                and not b["credentials"]
                and b["body"]
                and b["bytes"]
                == (
                    16
                    if key == "prefix"
                    else BODY_BYTES
                    if method == "POST" or key == "body-drop"
                    else 0
                )
                and decision == 204
                and a["send"] <= b["us"] <= c["end"],
                arm + " business " + key,
            )
        if response == 200 and method != "HEAD" and key not in EVENTS:
            require(c["echo"] == apps[-1]["origin"], "client/origin " + key)
    s = row["samples"]

    def event(key, field="business"):
        return group(field, ids[key])[0]

    if arm != "C":
        require(
            row["socket_removed"]
            and not any(s["idle"][k] for k in IDLE)
            and s["idle"]["fd"] <= s["start"]["fd"] + 1
            and s["idle"]["upstream_opened_total"] == s["idle"]["upstream_closed_total"]
            and s["idle"]["retries_total"] == (3 if arm == "N" else 0),
            "quiescence " + arm,
        )
    if arm == "N":
        require(
            s["both"]["upstream_in_use"] == 2
            and all(
                any(
                    p["origin"] == name
                    and p["safe"]
                    and p["status"] == 200
                    and s["both"]["us"] < p["us"] < clients["full"]["us"]
                    for p in row["probes"]
                )
                for name in ("A", "B")
            )
            and s["one"]["upstream_in_use"] == 1
            and s["both"]["healthy_targets"] == s["both"]["target_count"]
            and s["idle"]["upstream_limit_total"] == 1
            and s["idle"]["upstream_header_timeout_total"] == 1
            and 300000
            <= clients["deadline"]["end"] - event("deadline")["us"]
            <= 1000000
            and s["both"]["us"]
            < clients["full"]["us"]
            < clients["held-a"]["end"]
            <= s["one"]["us"]
            < clients["released"]["us"]
            < clients["held-b"]["end"],
            "native",
        )
        return {
            "native_samples": len(ids),
            "retries": s["idle"]["retries_total"],
            "fd": [s[k]["fd"] for k in ("start", "idle")],
        }
    probes = row["probes"]
    require(
        [p["seq"] for p in probes] == list(range(1, len(probes) + 1))
        and all(p["safe"] and p["origin"] in "ABC" for p in probes),
        arm + " probe privacy",
    )

    def transition(seq, code, req):
        entries = [
            p
            for p in probes
            if p["origin"] == "A"
            and p["status"] == code
            and row["events"][seq] < p["us"] <= p["send"] < clients[req]["us"]
        ]
        require(len(entries) >= 2, arm + " probes " + seq)

    transition("exclude", 503, "after-down")
    transition("recover", 200, "after-up")
    require(
        clients["sse"]["first"] < row["events"]["exclude"]
        and clients["after-down"]["end"]
        < min(clients["sse"]["end"], clients["ws"]["end"])
        and event("ws")["frames"] == 2
        and clients["ws"]["frames"] == 2,
        arm + " stream survival",
    )
    require(
        {event(key)["origin"] for key in (H2[0], H2[2])} == {"A", "B"}
        and len({clients[key]["port"] for key in H2}) == 1
        and max(event(key, "auth")["us"] for key in H2) < event(H2[2], "auth")["send"]
        and clients[H2[2]]["end"]
        < event(H2[1], "auth")["send"]
        <= clients[H2[1]]["end"]
        < event(H2[0], "auth")["send"]
        and event("h2-reset", "auth")["us"]
        <= clients["h2-reset"]["end"]
        <= event("h2-reset", "auth")["closed"],
        arm + " H2 ordering",
    )
    require(
        event("slow-header")["send"] - event("slow-header")["us"] >= 200000,
        "header delay",
    )
    late = event("auth-late", "auth")
    duration = clients["auth-late"]["end"] - late["us"]
    require(
        4800000 <= duration <= 6000000 if arm == "K" else duration >= 5200000,
        arm + " auth deadline",
    )
    if arm == "K":
        require(
            s["idle"]["generation"] == 4
            and s["same"]["generation"] == 2
            and s["same"]["health_inherited_total"] == 1
            and s["overlap"]["retired_generations"] == 1
            and s["rejected"]["generation"] == 3
            and s["rejected"]["reload_failure_total"] == 1
            and s["idle"]["upstream_connect_refused_total"] >= 2
            and s["idle"]["attempts_total"] == len(ids) + len(row["business"]) + 1
            and len(
                {
                    clients[k]["port"]
                    for k in ("down", "same", "changed", "rejected", "rollback")
                }
            )
            == 1
            and max(event("pending", "auth")["us"], clients["overlap-sse"]["first"])
            < s["overlap"]["us"]
            < clients["changed"]["end"]
            < min(event("pending", "auth")["send"], clients["overlap-sse"]["end"])
            and clients["rejected"]["end"]
            < row["events"]["rollback"]
            < clients["rollback"]["us"],
            "generation and attempt accounting",
        )
        require(
            [k["version"] for k in row["activated"]] == [1, 2, 3, 1]
            and all(
                k["digest"] == row["hashes"][str(k["version"])]
                and k["rejected"] == (k["version"] == 3)
                for k in row["activated"]
            ),
            "reload hashes",
        )
    return {
        "requests": len(clients),
        "auth": len(row["auth"]),
        "origin": dict(Counter(b["origin"] for b in row["business"])),
        "post": sum(c[1] == "POST" for c in spec.values()),
        "post_receipts": sum(b["method"] == "POST" for b in row["business"]),
        "probe": len(probes),
        "late_ms": duration / 1000,
        "late_status": clients["auth-late"]["status"],
        "partial_status": clients["partial"]["status"],
        "rejected_or_interrupted_auth": sum(c[2] != 204 for c in spec.values()),
        "bad_identity_or_delivery": 0,
        "replayed_post": 0,
    }


def audit(path):
    seal = path.with_suffix(".plan.json")
    spec = json.loads(seal.read_text())
    row = json.loads(path.read_text())
    require(
        plan(spec["tools"]) == spec
        and row["seal"] == sha(seal)
        and 0 < row["elapsed_s"] <= CAP,
        "dry run",
    )
    cfg = row["configs"]
    arms = row["arms"]
    require(
        arms["C"]["startup"] == cfg["source"] == cfg["1"]["input"]
        and arms["N"]["startup"] == cfg["native"]
        and arms["K"]["startup"] == cfg["1"]["copies"][0]
        and all(
            cfg[v]["copies"] == [arms["K"]["hashes"][v]] * 2 for v in ("1", "2", "3")
        ),
        "input binding",
    )
    summary = {arm: verify(arm, arms[arm]) for arm in "CKN"}
    mutations = {
        "swap_target": lambda r: r["business"][0].update(origin="A"),
        "leak": lambda r: r["business"][0].update(credentials=1),
        "id": lambda r: r["business"][0].update(identity=False),
        "rewrite": lambda r: r["business"][0].update(path="other"),
        "replay": lambda r: r["business"].append(r["business"][0]),
        "missing": lambda r: r["business"].pop(0),
        "probe_as_order": lambda r: r["business"].append(r["probes"].pop() | {"id": 0}),
        "after_deny": lambda r: r["business"].append(
            r["business"][0] | {"id": spec["ids"]["auth-403"]}
        ),
        "excluded": lambda r: next(
            b for b in r["business"] if b["id"] == spec["ids"]["after-down"]
        ).update(origin="A"),
        "generation": lambda r: r["samples"]["rejected"].update(generation=4),
        "recovery": lambda r: r["events"].update(
            recover=r["clients"]["after-up"]["end"]
        ),
    }
    for name, change in mutations.items():
        bad = deepcopy(arms["K"])
        change(bad)
        try:
            verify("K", bad)
        except ValueError:
            continue
        raise ValueError("accepted " + name)
    return summary | {
        "mutations_detected": list(mutations),
        "reference_pipe_discarded": arms["C"]["reference_pipe"],
        "elapsed_s": row["elapsed_s"],
        "differential_scenarios": [s for s in PAIR if not s.startswith("after-")]
        + ["after-down", "after-up"],
        "generation_samples": len(GEN),
    }
