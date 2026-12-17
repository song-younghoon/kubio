"""Predeclared M37 order contracts and a socket-free receipt oracle."""

import json
from collections import Counter
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST, OTHER = "orders.test", "other.test"
IP = {
    "peer": "127.0.0.1",
    "front": "127.0.0.2",
    "next": "127.0.0.3",
    "A": "127.0.0.10",
    "B": "192.0.2.11",
    "C": "192.0.2.99",
    "D": "192.0.2.13",
    "E": "192.0.2.14",
    "F": "192.0.2.15",
}
# TLS tag -> source, SNI, expected leaf
LANES = {
    "main": ("front", HOST, "old"),
    "direct": ("peer", HOST, "old"),
    "spoof": ("peer", OTHER, "other"),
    "second": ("front", OTHER, "other"),
    "rotated": ("front", HOST, "new"),
    "moved": ("next", HOST, "new"),
}
# Case, H2 socket, selected address (None if no selection), HTTP,
# session GET result, business peer, admitted configuration generation.
CASES = [
    ("direct_spoof", "spoof", "peer", 200, 204, "A", 1),
    ("required_direct", "direct", None, 403, None, None, 1),
    ("missing", "main", None, 400, None, None, 1),
    ("invalid_chain", "main", None, 400, None, None, 1),
    ("socket_front", "main", "A", 200, 204, "A", 1),
    ("multihop", "main", "A", 200, 204, "A", 1),
    ("parallel_B", "main", "B", 200, 204, "A", 1),
    ("mapped", "main", "A", 200, 204, "A", 1),
    ("A_after_burst", "main", "A", 429, None, None, 1),
    ("B_same_h2", "main", "B", 200, 204, "A", 1),
    ("admin_denied", "main", "C", 403, None, None, 1),
    ("second_site", "second", "A", 200, 204, "A", 1),
    ("session_denied", "main", "D", 403, 403, None, 1),
    ("session_fault", "main", "D", 503, 503, None, 1),
    ("session_again", "main", "D", 403, 403, None, 1),
    ("no_refund", "main", "D", 429, None, None, 1),
    ("origin_failure", "main", "E", 503, 204, "A", 1),
    ("saturated", "main", "F", 503, None, None, 1),
    ("origin_failure2", "main", "E", 503, 204, "A", 1),
    ("standby", "main", "E", 200, 204, "B", 1),
    ("cert_rotated", "rotated", "A", 429, None, None, 1),
    ("approving", "main", "B", 200, 204, "A", 1),
    ("unrelated", "main", "A", 429, None, None, 2),
    ("B_after_wait", "main", "B", 429, None, None, 2),
    ("same_reload", "main", "A", 429, None, None, 3),
    ("invalid_reload", "main", "A", 429, None, None, 3),
    ("refill", "main", "A", 200, 204, "A", 3),
    ("next_empty", "main", "A", 429, None, None, 3),
    ("old_proxy", "main", None, 403, None, None, 4),
    ("new_proxy", "moved", "A", 200, 204, "A", 4),
    ("rollback", "main", "A", 200, 204, "A", 5),
]
INDEX = {row[0]: i for i, row in enumerate(CASES, 1)}


def plan():
    return {
        "schema": "m37.shop.1",
        "cap_s": 35,
        "refill_us": 6000000,
        "client_capacity": 4,
        "columns": "case,lane,address,http,auth,origin,generation",
        "cases": [list(x) for x in CASES],
        "template": sha256((HERE / "orders.toml.in").read_bytes()).hexdigest(),
    }


def check(ok, label):
    if not ok:
        raise ValueError("shop: " + label)


def config(ports, label):
    text = (HERE / "orders.toml.in").read_text()
    for key, port in ports.items():
        text = text.replace("@" + key + "@", "127.0.0.1:" + str(port))
    if label in ("initial", "rollback"):
        return text
    base, orders, admin, rest = text.split("[[site.route]]", 3)
    text = f"{base}[[site.route]]{admin}[[site.route]]{orders}[[site.route]]{rest}".replace(
        '"v1"', '"v2"'
    )
    if label == "invalid":
        return text.replace("burst = 3", "burst = 0", 1)
    if label == "changed":
        return text.replace('"127.0.0.2/32", ', "", 1)
    return text


def check_inputs(d):
    check(
        d["plan"] == plan() and len(d["binary"]) == 64 and 0 < d["seconds"] <= 35,
        "plan",
    )
    check(set(d["tls"]) == set(LANES), "TLS sockets")
    check(len({l["fingerprint"] for l in d["leaves"].values()}) == 3, "distinct keys")
    for tag, (source, host, leaf) in LANES.items():
        s = d["tls"][tag]
        check(
            s["peer"] == source
            and s["alpn"] == "h2"
            and s["host"] == host
            and not s["resumed"]
            and s["fingerprint"] == d["leaves"][leaf]["fingerprint"],
            tag,
        )
    ops = d["operations"]
    labels = [
        "initial",
        "initial",
        "update",
        "same",
        "invalid",
        "changed",
        "rollback",
        "rollback",
    ]
    check(
        [o["command"] for o in ops]
        == ["check", "cert reload"] + ["reload"] * 5 + ["stop"],
        "commands",
    )
    for op, label in zip(ops, labels, strict=True):
        expected = sha256(config(d["ports"], label).encode()).hexdigest()
        check(
            op["config"] == expected and bool(op["code"]) == (label == "invalid"),
            "config " + label,
        )
    return [op for op in ops if op["command"] == "reload" and op["code"] == 0]


def deliveries(d, reloads):
    observed = []
    streams = Counter()
    fronts = {"required_direct", "direct_spoof", "old_proxy"}
    check(len(d["client"]) == len(CASES), "request count")
    for table, idx in [("auth", 4), ("orders", 5)]:
        check(
            Counter(r["id"] for r in d[table])
            == Counter(i for i, c in enumerate(CASES, 1) if c[idx]),
            table + " receipts",
        )
    # Expected chain comes from inputs at the sender; the server never supplies
    # the expected client address or expected recipients.
    for i, (kind, lane, addr, code, auth, peer, gen) in enumerate(CASES, 1):
        r = d["client"][i - 1]
        streams[lane] += 1
        check(
            r["id"] == i
            and r["lane"] == lane
            and r["peer"] == LANES[lane][0]
            and r["stream"] == 2 * streams[lane] - 1
            and not r["private"],
            kind + " stream",
        )
        chain = {
            "missing": [],
            "invalid_chain": ["unknown, 127.0.0.3"],
            "multihop": ["untrusted, 127.0.0.10", "127.0.0.3"],
            "mapped": ["::ffff:127.0.0.10"],
        }
        sent = chain.get(kind, [IP["A"] if kind in fronts else IP.get(addr)])
        check(
            sha256(json.dumps(sent).encode()).hexdigest() == r["chain_hash"],
            kind + " input",
        )
        check(
            r["path"]
            == ("/admin/panel" if kind == "admin_denied" else "/api/orders?view=full"),
            kind + " path",
        )
        check(r["status"] == code and r["origin"] == peer, kind + " result")
        check(
            1 + sum(op["end"] < r["start"] for op in reloads) == gen,
            kind + " generation",
        )
        check(r["start"] < r["end"], kind + " duration")
        if code == 429:
            check(1 <= r["retry"] <= 6 and r["no_store"], kind + " retry")
        got = [a for a in d["auth"] if a["id"] == i]
        post = [a for a in d["orders"] if a["id"] == i]
        for row in got + post:
            check(
                row["host"]
                and row["address"] == [addr]
                and not row["aliases"]
                and row["user"] == i % 2
                and r["start"] <= row["us"] <= r["end"],
                kind + " identity",
            )
        if auth:
            a = got[0]
            check(
                a["valid"]
                and a["status"] == auth
                and a["method"] == "GET"
                and not a["bytes"]
                and a["us"] <= a["reply"] <= r["end"],
                kind + " auth",
            )
        if peer:
            b = post[0]
            check(
                b["uri"]
                and b["body"]
                and b["clean"]
                and b["identity"]
                and b["method"] == "POST"
                and b["bytes"] == r["bytes"] == 33 + len(str(i))
                and b["target"] == peer
                and b["status"] == code
                and b["revision"] == ("v1" if gen in (1, 5) else "v2")
                and b["us"] >= got[0]["reply"],
                kind + " business",
            )
        observed.append(
            {
                "id": i,
                "kind": kind,
                "peer": r["peer"],
                "address": addr,
                "status": r["status"],
                "auth": len(got),
                "orders": len(post),
                "target": r["origin"],
                "generation": gen,
                "retry": r["retry"],
            }
        )

    def record(kind):
        return d["client"][INDEX[kind] - 1]

    real = record("socket_front")
    check(real["front_accepted"] == "A" and real["front_claim"] == "C", "real front")
    a, b = record("multihop"), record("parallel_B")
    check(a["start"] < b["start"] < b["end"] < a["end"], "reverse completion")
    held = next(a for a in d["auth"] if a["id"] == INDEX["approving"])
    check(
        held["us"] < reloads[0]["start"] < reloads[0]["end"] < held["reply"],
        "held approval",
    )
    check(
        record("invalid_reload")["end"] - real["start"] < 6000000
        and record("refill")["start"] - real["end"] >= 6000000
        and record("rollback")["end"] - real["start"] < 12000000,
        "refill boundary",
    )
    check(record("A_after_burst")["retry"] == 6, "seconds rounded up")
    return observed


def state(d):
    snaps = d["samples"]
    for name, gen, entries in [
        ("start", 1, 0),
        ("no_refund_done", 1, 3),
        ("saturated_done", 1, 4),
        ("standby_done", 1, 4),
        ("rotated", 1, 4),
        ("partial", 1, 4),
        ("update", 2, 4),
        ("same", 3, 4),
        ("invalid", 3, 4),
        ("next_empty_done", 3, 4),
        ("changed", 4, 0),
        ("rollback", 5, 0),
        ("quiet", 5, 1),
    ]:
        s = snaps[name]
        check(
            s["generation"] == gen and s["retired_aborted_total"] == 0,
            name + " generation",
        )
        limits = sorted(s["clients"], key=lambda x: x["site"])
        check(len(limits) == 2 and limits[0]["site"] == 0, name + " sites")
        for client, n in zip(
            limits, [entries, 0 if name == "start" else 2], strict=True
        ):
            (l,) = client["limits"]
            check(
                l["name"] == "orders" and l["entries"] == n and l["max_clients"] == 4,
                name + " buckets",
            )
    # Both origin failures are bounded by their independent POST receipt and
    # client completion. Local failures must not contribute to this window.
    bounds = [
        (b["us"] + 1500000, d["client"][b["id"] - 1]["end"] + 1500000)
        for b in d["orders"]
        if b["status"] == 503
    ]
    check(len(bounds) == 2, "origin failures")
    for name, n in (
        ("no_refund_done", 0),
        ("saturated_done", 1),
        ("standby_done", 2),
        ("rotated", 2),
        ("partial", 1),
    ):
        s = snaps[name]
        a, b = s["policy"]["targets"]
        check(
            a["failures"] == n
            and a["contributions"] == (2 if name == "partial" else n)
            and not b["contributions"]
            and s["healthy"] == [n != 2, True]
            and a["excluded"] == (n == 2)
            and a["active_up"]
            and b["active_up"],
            name + " passive failures",
        )
        if name in ("rotated", "partial"):
            check(
                sum(lo > s["end"] for lo, _ in bounds) == n
                and sum(hi < s["start"] for _, hi in bounds) == 2 - n,
                name + " passive expiry",
            )
    check(
        {
            p["target"]
            for p in d["probes"]
            if snaps["rotated"]["end"] < p["us"] < snaps["partial"]["start"]
        }
        == {"A", "B"}
        and all(p["valid"] and p["status"] == 200 for p in d["probes"]),
        "health",
    )
    for name, leaf in (("start", "old"), ("rotated", "new"), ("quiet", "new")):
        check(
            snaps[name]["certs"]
            == {
                HOST: d["leaves"][leaf]["fingerprint"],
                OTHER: d["leaves"]["other"]["fingerprint"],
            },
            name + " active certificates",
        )
    c = next(c for c in snaps["rotated"]["clients"] if c["site"] == 0)
    check(
        (c["invalid"], c["proxy_denied"], c["acl_denied"], c["origin_503"])
        == (2, 1, 1, 2),
        "reasons",
    )
    lim = c["limits"][0]
    check(
        (lim["allowed"], lim["limited"], lim["saturated"]) == (11, 2, 1), "debit counts"
    )
    check(
        (c["auth_denied"], c["auth_error"], c["origin_429"]) == (2, 1, 0),
        "session counters",
    )
    check(
        snaps["update"]["retired_generations"] >= 1
        and snaps["update"]["active_requests"] >= 1,
        "in-flight authorization on previous generation",
    )
    keys = (
        "connections",
        "upstream_in_use",
        "upstream_waiting",
        "retired_generations",
        "active_requests",
        "auth_jobs_active",
    )
    q = snaps["quiet"]
    check(
        q["reload_success_total"] == 4
        and q["reload_failure_total"] == 1
        and not any(q[k] for k in keys),
        "drain",
    )
    check(
        not d["exit"]
        and not d["secret_hits"]
        and not any(d["cleanup"]["upstream"].values())
        and d["cleanup"]["process_gone"]
        and d["cleanup"]["socket_gone"],
        "cleanup",
    )
    return {
        stage: dict(
            {k: snaps[stage][k] for k in ("fd", "pss_kib", "upstream", *keys)},
            buckets=[
                c["limits"][0]["entries"]
                for c in sorted(snaps[stage]["clients"], key=lambda c: c["site"])
            ],
        )
        for stage in ("start", "rotated", "update", "quiet")
    }


def validate(d):
    rows = deliveries(d, check_inputs(d))
    return {
        "contracts": len(rows),
        "requests": rows,
        "auth": len(d["auth"]),
        "orders": len(d["orders"]),
        "probes": len(d["probes"]),
        "resources": state(d),
        "seconds": d["seconds"],
        "binary": d["binary"],
    }


def audit(d):
    result = validate(d)
    bad = {
        "missing": lambda m: m["auth"].pop(),
        "duplicate": lambda m: m["orders"].append(m["orders"][0]),
        "wrong_address": lambda m: m["auth"][0].update(address=["A"]),
        "policy": lambda m: m["samples"]["quiet"]["clients"][0]["limits"][0].update(
            name="wrong"
        ),
        "after_denial": lambda m: m["orders"][0].update(id=INDEX["session_denied"]),
        "reset": lambda m: m["client"][INDEX["same_reload"] - 1].update(status=200),
        "passive": lambda m: m["samples"]["saturated_done"]["policy"]["targets"][
            0
        ].update(contributions=2),
        "generation": lambda m: m["samples"]["invalid"].update(generation=4),
        "wrong_user": lambda m: m["orders"][0].update(identity=False),
        "reverse": lambda m: m["client"][INDEX["parallel_B"] - 1].update(
            end=m["client"][INDEX["multihop"] - 1]["end"]
        ),
    }
    for name, change in bad.items():
        altered = deepcopy(d)
        change(altered)
        try:
            validate(altered)
        except ValueError:
            continue
        raise ValueError("undetected mutation " + name)
    result["mutations"] = sorted(bad)
    return result


def verify(root):
    root = Path(root)
    if (root / "shop.plan.json").exists():
        check(json.loads((root / "shop.plan.json").read_text()) == plan(), "dry run")
    return audit(json.loads((root / "shop.json").read_text()))


def markdown(summary):
    lines = [
        "|주문 실습|상대|판정 주소|HTTP|인증 GET|업무 POST|원점|세대|",
        "|---|---|---|---:|---:|---:|---|---:|",
    ]
    for r in summary["requests"]:
        lines.append(
            "|"
            + "|".join(
                str(r[k]) if r[k] is not None else "–"
                for k in (
                    "kind",
                    "peer",
                    "address",
                    "status",
                    "auth",
                    "orders",
                    "target",
                    "generation",
                )
            )
            + "|"
        )
    return "\n".join(lines)
