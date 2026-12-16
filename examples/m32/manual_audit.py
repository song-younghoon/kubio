"""Independent replay of manual certificate, origin and credential observations."""

import hashlib
import json
from copy import deepcopy
from pathlib import Path

FILES = Path(__file__).parent
FIELDS = [
    "site",
    "host",
    "source",
    "available",
    "not_before",
    "not_after",
    "remaining_seconds",
    "fingerprint_sha256",
    "version",
    "last_success",
    "state",
    "renew_at",
    "retry_at",
    "failure_reason",
    "consecutive_failures",
]
REASONS = {
    "mismatch": "key_mismatch",
    "san": "invalid_san",
    "expired": "invalid_validity",
    "purpose": "invalid_usage",
    "missing": "read_cert",
    "chain": "invalid_chain",
    "static": "key_in_static_root",
}
REJECT = list(REASONS)
CONTRACTS = {
    "M01": "check leaves no state or peer requests while listener port occupied",
    "M02": "verified local CA and local response plus exact HTTP redirect",
    "M03": "unknown and TLS-disabled SNI rejected, cross-host request 421",
    "M04": "all manual and local fingerprints match owner-only service state",
    "M05": "one invalid key aborts both candidates",
    "M06": "SAN mismatch aborts both candidates",
    "M07": "expired credential aborts both candidates",
    "M08": "wrong usage aborts both candidates",
    "M09": "unreadable file aborts both candidates",
    "M10": "two-site publication changes both fingerprints and versions",
    "M11": "same pair no-op",
    "M12": "existing HTTP/1.1 connection and bidirectional WebSocket retained",
    "M13": "fresh verified HTTP/3 handshakes with changed certificate",
    "M14": "session denial isolated with exactly-once authorized POST and rewritten URI",
    "M15": "passive deadline unaffected during manual changes",
    "M16": "disk origin swap effective only on full reload",
    "M17": "simultaneous reloads resolve only active file paths",
    "M18": "rollback, failed restart on damaged disk, recovery and local reuse",
    "M20": "invalid chain aborts both candidates",
    "M21": "key path redirected to a static file aborts both candidates",
    "M19": "quiescent slots and bounded descriptors after repeated changes",
}
# Request numbers are independent of delivery source. A denial must never arrive.
ORDERS = [
    ("A", 200),
    ("A", 503),
    ("A", 503),
    ("B", 200),
    ("B", 200),
    (None, 403),
    ("B", 200),
    ("B", 503),
    ("B", 503),
    ("A", 200),
    ("A", 200),
    ("A", 200),
]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def plan(exe):
    return {
        "contracts": CONTRACTS,
        "kubio": str(exe),
        "kubio_sha256": digest(exe),
        "inputs": {
            name: digest(FILES / name)
            for name in ["manual.toml.in", "manual_audit.py", "demo.py", "orders.py"]
        },
        "orders": [list(x) for x in ORDERS],
        "clock": "monotonic us, certificate lifetime UTC Unix seconds",
        "p17": "15s. First expiry bounded by the origin header write and client header receipt with 20ms tolerance. Stop on early recovery or deadline shift.",
        "cap_s": 35,
        "estimated_s": {
            "prepare": 1,
            "checks_and_tls": 5,
            "orders_and_reload": 6,
            "cleanup": 2,
        },
        "limits": "idle active, probes, upstream, auth and retired counts zero. FD rise <=2 and tasks rise <=3 over six rotations.",
    }


def check(value, stage):
    if not value:
        raise ValueError(stage)


def verify(data):
    check(data["elapsed_s"] <= 35 and data["secret_hits"] == 0, "safety")
    check(data["read_only"] and data["private"] == 0o600, "check and socket")
    check(
        data["redirect"] == [308, True] and data["local"] == [200, "local"],
        "local and redirect",
    )
    check(
        data["unknown.test"] and data["plain.test"] and data["mismatch"] == 421, "names"
    )
    events = data["events"]
    commands = data["commands"]
    first, second = data["published"]
    check(len(set(first + second)) == 4, "four distinct leaves")
    local = events["initial"]["fingerprints"][2]["sha256"]
    labels = [
        "initial",
        "excluded",
        *REJECT,
        "new",
        "again",
        "repeat",
        "swapped",
        "second_excluded",
        "race",
        "rollback",
        "restart",
    ]
    check(
        [i["swapped"] for i in data["inputs"]] == [False, True, False]
        and len({i["hash"] for i in data["inputs"]}) == 3,
        "inputs",
    )
    check(
        events["excluded"]["us"] < data["inputs"][1]["us"] < events["mismatch"]["us"],
        "pending TOML",
    )
    previous = -1
    for label in labels:
        row = events[label]
        gen = (
            2
            if label in ("swapped", "second_excluded")
            else 3
            if label in ("race", "rollback")
            else 1
        )
        expected = (
            second
            if label in ("new", "again", "repeat", "swapped", "second_excluded", "race")
            else first
        )
        check(
            row["generation"] == gen and previous < row["start"] <= row["us"],
            "generation " + label,
        )
        previous = row["us"]
        sites = row["sites"]
        check(
            [s["host"] for s in sites]
            == ["manual.test", "second.test", "localhost", "plain.test"],
            "hosts",
        )
        check(
            [s["source"] for s in sites] == ["manual", "manual", "local", "off"],
            "source",
        )
        check(row["minimum"] == min(x["not_after"] for x in sites[:3]), "minimum")
        check(
            [x["sha256"] for x in row["fingerprints"]] == expected + [local],
            "client publication " + label,
        )
        for s, tls in zip(sites[:3], row["fingerprints"], strict=True):
            check(
                s["available"]
                and s["fingerprint_sha256"] == tls["sha256"]
                and s["site"] == tls["site"]
                and not tls["resumed"],
                "active",
            )
            check(
                s["not_before"] <= row["utc"] < s["not_after"]
                and abs(s["remaining_seconds"] - (s["not_after"] - row["utc"])) <= 2,
                "validity",
            )
        check(
            not sites[3]["available"]
            and sites[3]["version"] == 0
            and not sites[3]["fingerprint_sha256"],
            "disabled",
        )
        for s in (sites[0], sites[1], sites[3]):
            check(
                s["state"] == "unmanaged" and not s["renew_at"] and not s["retry_at"],
                "schedule",
            )
        check(
            sites[2]["state"] == "scheduled"
            and sites[2]["renew_at"] < sites[2]["not_after"],
            "local",
        )
        if label in ("initial", "new", "race"):
            check(
                row["h3"]
                == {
                    "status": 200,
                    "body": True,
                    "resumed": False,
                    "fingerprint": expected[1],
                    "alpn": "h3",
                },
                "QUIC " + label,
            )
    versions = lambda name: [s["version"] for s in events[name]["sites"][:2]]
    for count, label in enumerate(REJECT, 1):
        cmd = commands[label]
        failed = events[label]["sites"][1]
        check(
            failed["failure_reason"] == REASONS[label]
            and failed["consecutive_failures"] == count,
            "failure reason " + label,
        )
        check(
            not cmd["ok"]
            and cmd["identified"]
            and versions(label) == versions("initial"),
            "abort " + label,
        )
    check(
        versions("new") == [v + 1 for v in versions("initial")]
        and versions("new") == versions("again"),
        "manual versions",
    )
    for name, n in {
        "new": 2,
        "again": 0,
        "rollback": 2,
        **{f"repeat{i}": 2 for i in range(6)},
    }.items():
        check(
            commands[name]["changed"] == n
            and commands[name]["generation"] == (3 if name == "rollback" else 1),
            "changed " + name,
        )
    check(
        commands["race"]["ok"]
        and commands["race"]["generation"] in (2, 3)
        and data["race_reload"] == 0,
        "race",
    )
    check(data["echo"] == [True, True, True], "WebSocket")
    check(data["reused_root"] and all(data["invalid_restart"]), "disk restore")
    receipts = data["receipts"]
    check(
        len(receipts["orders"]) == len(ORDERS) - 1
        and len(data["clients"]) == len(ORDERS) == len(receipts["auth"]),
        "counts",
    )
    queue = iter(receipts["orders"])
    for i, ((target, status), client, auth) in enumerate(
        zip(ORDERS, data["clients"], receipts["auth"], strict=True), 1
    ):
        check(
            auth["id"] == i == client["id"]
            and auth["user"] == i % 2
            and auth["status"] == (403 if target is None else 204)
            and all(auth[k] for k in ["valid", "uri", "forwarded"]),
            "gate",
        )
        check(
            client["status"] == status
            and client["origin"] == target
            and client["us"] <= auth["us"] <= client["end"],
            "client",
        )
        check(
            client["sha256"] == (first[0] if i <= 6 or i >= 11 else second[0]),
            "kept TLS",
        )
        if target:
            o = next(queue)
            check(
                o["id"] == i
                and o["target"] == target
                and o["user"] == i % 2
                and o["method"] == "POST"
                and o["status"] == status,
                "target",
            )
            check(
                o["body"]
                and o["uri"]
                and o["identity"]
                and not o["private"]
                and auth["us"] <= o["us"] <= o["headers"] <= client["end"],
                "identity",
            )
    check(
        {p["target"] for p in receipts["probes"]} == {"A", "B"}
        and all(p["valid"] and p["status"] == 200 for p in receipts["probes"]),
        "probes",
    )
    lower = receipts["orders"][1]["headers"] + 15_000_000
    upper = data["clients"][1]["end"] + 15_000_000
    for name in ("excluded", *REJECT, "new", "again", "repeat"):
        row = events[name]
        state = row["first"]
        check(
            state["failures"] == state["contributions"] == 2
            and state["active_up"]
            and state["excluded"]
            and not row["next"],
            "P17 exclusion",
        )
        delta = state["remaining_ms"] * 1000
        check(
            row["start"] + delta <= upper + 20_000
            and row["us"] + delta >= lower - 20_000,
            "expiry",
        )
    check(
        not events["swapped"]["first"]["failures"]
        and events["second_excluded"]["first"]["excluded"],
        "new origin",
    )
    for name, sample in data["samples"].items():
        check(
            all(v == 0 for k, v in sample.items() if k not in ("tasks", "fd")),
            "idle " + name,
        )
    before, after = (data["samples"][k] for k in ("before", "after"))
    check(
        after["fd"] <= before["fd"] + 2 and after["tasks"] <= before["tasks"] + 3,
        "resource growth",
    )


def evaluate(raw):
    verify(raw)
    mutations = {
        "fingerprint": lambda d: d["events"]["new"]["fingerprints"][0].update(
            sha256=d["published"][0][0]
        ),
        "wrong-host": lambda d: d["events"]["new"]["sites"][1].update(
            host="unknown.test"
        ),
        "partial": lambda d: d["events"]["mismatch"]["fingerprints"][0].update(
            sha256=d["published"][1][0]
        ),
        "generation": lambda d: d["events"]["new"].update(generation=2),
        "deadline": lambda d: d["events"]["again"]["first"].update(remaining_ms=1),
        "wrong-origin": lambda d: d["receipts"]["orders"][4].update(target="A"),
        "duplicate": lambda d: d["receipts"]["orders"].append(
            d["receipts"]["orders"][0]
        ),
    }
    for label, f in mutations.items():
        altered = deepcopy(raw)
        f(altered)
        try:
            verify(altered)
        except ValueError:
            continue
        raise ValueError("undetected " + label)
    return {
        "contracts": len(CONTRACTS),
        "mutations": sorted(mutations),
        "post": len(ORDERS),
        "received": len(raw["receipts"]["orders"]),
        "quic": 3,
        "generations": [1, 2, 3, 1],
        "idle": raw["samples"],
        "elapsed_s": raw["elapsed_s"],
    }


def audit(path):
    path = Path(path)
    sealed = json.loads(path.with_suffix(".plan.json").read_text())
    data = json.loads(path.read_text())
    check(
        sealed["contracts"] == CONTRACTS and data["sha256"] == sealed["kubio_sha256"],
        "sealed plan",
    )
    for name, h in sealed["inputs"].items():
        check(digest(FILES / name) == h, "source " + name)
    return evaluate(data)
