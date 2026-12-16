"""Replay client, issuer, socket and peer ledgers without live services."""

import json
from copy import deepcopy

WINDOW = 9200
GUARD = 60000  # Microseconds
ORDERS = "A-AABBBBAA"
CONTROLS = {"off": "AAAAAA", "main": "AAABAA", "refail": "AAABAB"}


def require(ok, why):
    if not ok:
        raise ValueError(why)


def expected():
    return {
        "auto": {
            "window_ms": WINDOW,
            "max_fails": 2,
            "authority": "HTTP-01",
            "target_by_id": ORDERS,
            "status_503": [3, 4],
            "status_403": [2],
            "stream": 6,
            "new_h2": [8, 9, 10],
            "renew_before_first_expiry": True,
            "controls": CONTROLS,
        },
        "contracts": {
            "O1": "HTTP-01 validation for issue and renewal, same account, matching client and status leaf, no resumption",
            "O2": "No challenge is seen by either peer. Auth denial 2 has no delivery",
            "O3": "No credential leakage. Verified identity, headers, original query and rewritten URI per operation",
            "O4": "Two A failures survive successful probes, each POST received once",
            "O5": "H2 SSE stays on B through verified fresh F2 and two further approved orders",
            "O6": "Post-publication old and new TLS connections use B, unchanged generation",
            "O7": "Remaining exclusion equals original first failure expiry bounds during renewal",
            "O8": "A gets new orders during partial expiry with one surviving failure and then zero",
            "O9": "Requests, permits and queue reach zero, no retired generations",
        },
        "basis": "UTC seconds for X.509. Elapsed monotonic us per run. Use origin header write and client header receipt to bracket each expiry. 60ms margin for the next choice, 1ms rounding for admin sample. Missing or ambiguous renewal overlap is inconclusive, never accepted.",
    }


def receipts(d, sequence, failures):
    """Join the four independent producers on synthetic request numbers."""
    clients = d["client"]
    expected_ids = list(range(1, len(sequence) + 1))
    require([r["id"] for r in clients] == expected_ids, "request sequence")
    require(
        sorted(a["id"] for a in d["auth"]) == expected_ids, "one authorization each"
    )
    accepted = [i for i in expected_ids if sequence[i - 1] != "-"]
    require(
        sorted(o["id"] for o in d["orders"]) == accepted,
        "unauthorized or duplicate origin",
    )
    require(d["secret_hits"] == 0, "private marker")
    auth = {a["id"]: a for a in d["auth"]}
    orders = {o["id"]: o for o in d["orders"]}
    probes = d["probes"]
    require(
        {p["target"] for p in probes} == {"A", "B"}
        and all(p["valid"] and p["status"] == 200 for p in probes),
        "health endpoint",
    )
    for i, (client, target) in enumerate(zip(clients, sequence, strict=True), 1):
        a = auth[i]
        # The client returns at the first data frame only for an open SSE.
        # A normal POST returns after the H2 StreamEnded event.
        stream = i == 6 and sequence == ORDERS
        first, last = ("received", "ended") if stream else ("ended", "received")
        require(
            a["user"] == i % 2 and a["valid"] and a["uri"] and a["forwarded"],
            "auth contract",
        )
        require(
            client["start"]
            <= a["us"]
            <= client["headers"]
            <= client[first]
            <= client[last]
            and not client["private"],
            "client chronology",
        )
        if target == "-":
            require(a["status"] == 403 == client["status"], "denied")
            continue
        status = 503 if i in failures else 200
        o = orders[i]
        require(
            a["status"] == 204
            and a["us"] <= o["us"] <= o["headers"] <= client["headers"],
            "business timing",
        )
        require(
            o["target"] == target and o["status"] == client["status"] == status,
            "origin or response",
        )
        require(
            o["user"] == a["user"]
            and o["identity"]
            and not o["private"]
            and o["body"]
            and o["uri"],
            "identity/body",
        )
        require(
            client["sse"] == stream
            and o["method"] == client["method"] == ("GET" if stream else "POST"),
            "SSE contract",
        )
        if not stream:
            require(client["body"] == target, "origin response body")
    s = d["samples"]
    require(
        {r["generation"] for r in s.values()} == {1}
        and all(not r["retired"] for r in s.values()),
        "generation",
    )
    require(
        all(not s["quiet"][key] for key in ("waiting", "in_use", "active")), "permits"
    )
    return orders


def deadline(d, i, ms):
    delta = ms * 1000
    return (
        next(o for o in d["orders"] if o["id"] == i)["headers"] + delta,
        d["client"][i - 1]["headers"] + delta,
    )


def verify_window(sample, events, ms):
    """Independent complete history, with no assumptions about the server timer."""
    lo, hi = sample["start"], sample["end"]
    policy = sample["policy"]
    require(policy["fail_duration_ms"] == ms and policy["max_fails"] == 2, "policy")
    a, b = policy["targets"]
    require(
        b["contributions"] == 0
        and not b["excluded"]
        and b["active_up"]
        and not b["failures"],
        "healthy alternate",
    )
    require(a["active_up"] and a["contributions"] == len(events), "causes isolated")
    live = []
    for before, after in events:
        if before > hi + GUARD:
            live.append((before, after))
        else:
            require(after < lo - GUARD, "inconclusive failure window")
    down = len(live) >= 2
    require(
        a["failures"] == len(live)
        and a["excluded"] == down
        and sample["healthy"] == [not down, True],
        "effective gate",
    )
    if down:
        before, after = live[0]
        remaining = 1000 * a["remaining_ms"]
        require(before - hi <= remaining <= after - lo + 1000, "exclusion deadline")
    else:
        require(a["remaining_ms"] == 0, "eligible timer")


def handshake(tls, cert, mode):
    require(
        tls["host"] == cert["host"] == "orders.test"
        and tls["alpn"] == "h2"
        and not tls["resumed"],
        "SNI or resumption",
    )
    require(
        cert["source"] == mode
        and cert["available"]
        and cert["site"] == 0
        and tls["fingerprint"] == cert["fingerprint_sha256"]
        and tls["from"]
        == cert["not_before"]
        <= tls["utc"]
        < tls["until"]
        == cert["not_after"],
        "leaf validity or fingerprint",
    )


def renewal(d):
    orders = receipts(d, ORDERS, [3, 4])
    s = d["samples"]
    old, new = d["tls"]["old"], d["tls"]["new"]
    a, b = s["initial"]["cert"], s["renewed"]["cert"]
    handshake(old, a, "acme")
    handshake(new, b, "acme")
    require(
        new["fingerprint"] != old["fingerprint"]
        and old["port"] != new["port"]
        and a["version"] + 1 == b["version"],
        "unchanged leaf",
    )
    require(d["account_reused"] and d["config_unchanged"], "account or config changed")
    require(
        s["quiet"]["ca"]["orders"] == s["quiet"]["ca"]["valid"] == 2
        and s["quiet"]["ca"]["http"] >= 2
        and s["quiet"]["ca"]["alpn"] == 0,
        "HTTP-01 evidence",
    )
    require(
        a["renew_at"] <= new["utc"] < b["renew_at"]
        and a["successes"] == 1
        and b["successes"] == 2,
        "renewal evidence",
    )
    events = [deadline(d, i, WINDOW) for i in (3, 4)]
    names = [
        "initial",
        "first",
        "excluded",
        "held",
        "renewed",
        "both",
        "partial",
        "clear",
        "quiet",
    ]
    previous = 0
    for j, name in enumerate(names):
        sample = s[name]
        require(previous <= sample["start"] <= sample["end"], "sample chronology")
        previous = sample["end"]
        cert = sample["cert"]
        expected_cert = a if j < 4 else b
        require(
            cert["version"] == expected_cert["version"]
            and cert["fingerprint_sha256"] == expected_cert["fingerprint_sha256"]
            and not cert["failures"],
            "certificate continuity",
        )
        verify_window(sample, events[:j], WINDOW)
    c = d["client"]
    post = c[6:8]
    require(
        all(x["conn"] == ("new" if x["id"] >= 8 else "old") for x in c),
        "connection mapping",
    )
    require(
        c[5]["body"]
        and c[5]["tail"]
        and c[5]["received"]
        <= s["held"]["start"]
        < s["renewed"]["end"]
        <= new["us"]
        <= post[0]["start"]
        < post[1]["start"]
        < orders[6]["release"]
        <= c[5]["ended"],
        "SSE continuity",
    )
    require(
        s["held"]["active"]
        and s["held"]["in_use"]
        and s["renewed"]["active"]
        and s["renewed"]["in_use"],
        "held stream",
    )
    require(
        all(
            any(
                p["target"] == o and s["held"]["end"] < p["us"] < s["renewed"]["start"]
                for p in d["probes"]
            )
            for o in "AB"
        ),
        "active checks during exclusion",
    )
    require(
        post[1]["headers"] + GUARD < events[0][0]
        and events[0][1] + GUARD < c[8]["start"] < events[1][0] - GUARD
        and c[9]["start"] > events[1][1] + GUARD,
        "inconclusive renewal overlap",
    )
    return {
        "contracts": list(expected()["contracts"]),
        "tls": [old["fingerprint"], new["fingerprint"]],
        "ca": s["quiet"]["ca"],
        "generation": s["quiet"]["generation"],
        "expiry_ranges_us": events,
        "renewed_us": s["renewed"]["end"],
        "remaining_ms": {
            name: s[name]["policy"]["targets"][0]["remaining_ms"] for name in names
        },
        "targets": "".join(
            orders[i]["target"] if i in orders else "-" for i in range(1, 11)
        ),
        "client_posts": sum(r["method"] == "POST" for r in c),
        "received_posts": sum(r["method"] == "POST" for r in orders.values()),
        "probes": len(d["probes"]),
    }


def control(d, label, sequence):
    failures = [1, 3, 5] if label == "refail" else [1, 3]
    receipts(d, sequence, failures)
    handshake(d["tls"]["old"], d["samples"]["initial"]["cert"], "local")
    for i in range(1, 7):
        snap = d["samples"][str(i)]
        if label == "off":
            require(snap["policy"] is None and all(snap["healthy"]), "omitted policy")
        else:
            verify_window(
                snap, [deadline(d, f, 2000) for f in failures if f <= i], 2000
            )
    return "".join(o["target"] for o in d["orders"])


def audit(path):
    data = json.loads(path.read_text())
    require(
        json.loads(path.with_suffix(".plan.json").read_text())["expected"]
        == expected(),
        "frozen expectations",
    )
    result = renewal(data["auto"])
    result["controls"] = {
        name: control(data[name], name, seq) for name, seq in CONTROLS.items()
    }
    mutations = {
        "same_leaf": lambda r: r["tls"]["new"].update(
            fingerprint=r["tls"]["old"]["fingerprint"]
        ),
        "host": lambda r: r["tls"]["new"].update(host="wrong.test"),
        "missing_renewal": lambda r: r["samples"]["quiet"]["ca"].update(valid=1),
        "generation": lambda r: r["samples"]["both"].update(generation=2),
        "expiry": lambda r: r["tls"]["new"].update(utc=r["tls"]["new"]["until"] + 1),
        "reset": lambda r: r["samples"]["renewed"]["policy"]["targets"][0].update(
            failures=0
        ),
        "extend": lambda r: r["samples"]["both"]["policy"]["targets"][0].update(
            remaining_ms=WINDOW
        ),
        "origin": lambda r: r["orders"][0].update(target="B"),
        "replay": lambda r: r["orders"].append(r["orders"][0]),
    }
    for label, mutate in mutations.items():
        damaged = deepcopy(data["auto"])
        mutate(damaged)
        try:
            renewal(damaged)
        except ValueError:
            continue
        raise ValueError("mutation undetected " + label)
    result["mutations"] = list(mutations)
    return result
