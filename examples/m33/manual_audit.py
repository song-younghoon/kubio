"""Offline replay from fixture certificate intervals, TLS observations and UTC deadlines."""

import hashlib
import json
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).parent
HOST = {"A": "alpha.test", "B": "beta.test", "C": "charlie.test", "P": "plain.test"}
FIELDS = [
    "site",
    "host",
    "source",
    "version",
    "not_before",
    "not_after",
    "remaining_seconds",
    "observed_at",
    "available",
    "fingerprint_sha256",
    "renew_at",
    "retry_at",
    "retry_margin_seconds",
    "consecutive_failures",
    "failure_reason",
    "risk",
    "risk_reasons",
    "action",
]
EVENT_FIELDS = [
    "event",
    "host",
    "site",
    "generation",
    "version",
    "previous",
    "risk",
    "risk_reasons",
    "at",
    "at_ms",
    "remaining_seconds",
    "retry_margin_seconds",
    "previous_generation",
]
RANK = {"off": -1, "normal": 0, "warning": 1, "critical": 2, "unavailable": 3}
CONTRACTS = {
    "M01": "A valid short manual leaf starts outside both thresholds, long B stays healthy.",
    "M02": "Warning without a read and successful full TLS at the warning deadline.",
    "M03": "Critical without a read and successful full TLS with three seconds remaining.",
    "M04": "Expiry without a read refuses a new connection at the server. B remains available.",
    "M05": "No-query critical episode survives in counters. Repeated reads cause no events.",
    "M06": "An invalid B blocks publication of a valid A and raises a warning only on B.",
    "M07": "A valid near-expiry replacement restores TLS but keeps a critical alarm.",
    "M08": "Successful retry with the original B clears the replacement failure.",
    "M09": "No-op publication of A leaves the critical deadline unchanged.",
    "M10": "A chain-only change increments version, preserves the leaf and critical risk.",
    "M11": "Longer replacement clears the alarm. Client verifies new host and leaf.",
    "M12": "Policy-only reload raises an alarm without changing the active leaf.",
    "M13": "Identical reload does not repeat the alarm.",
    "M14": "Reordering and insertion preserve A's identity and C takes the old index.",
    "M15": "CLI sorts problems by urgency and then expiry. Text includes the next command.",
    "M16": "Invalid policy fails check and reload. The last good policy remains.",
    "M17": "Disabling C retires its alarm and time series without reporting recovery.",
    "M18": "Removing A retires its alarm and denies new TLS without reporting recovery.",
    "M19": "Re-adding A starts observation anew.",
    "M20": "Restart re-emits active warning. Relaxing policy clears it.",
    "M21": "Regular status, explicit health codes, filtered summary and metrics agree.",
    "M22": "No socket, starting, draining, malformed, old, oversized and invalid arguments fail closed.",
    "M23": "Blocked stderr drops bounded events. Current risk, publication and verified HTTPS remain live.",
}
# Each observation follows a known operation. Disk changes take effect only on publication.
VIEWS = {
    "initial": ("initial", 1, "A1"),
    "expired": ("initial", 1, "A1"),
    "repeat": ("initial", 1, "A1"),
    "bad": ("initial", 1, "A1"),
    "short": ("initial", 1, "A2"),
    "same": ("initial", 1, "A2"),
    "chain": ("initial", 1, "A2"),
    "restored": ("initial", 1, "A3"),
    "policy": ("policy", 2, "A3"),
    "identical": ("policy", 3, "A3"),
    "insert": ("insert", 4, "A3"),
    "urgent": ("urgent", 5, "A3"),
    "refused": ("urgent", 5, "A3"),
    "disable": ("disable", 6, "A3"),
    "delete": ("delete", 7, "A3"),
    "readd": ("readd", 8, "A3"),
    "restart": ("readd", 1, "A3"),
    "relax": ("relax", 2, "A3"),
    "blocked": ("small6", 8, "A3"),
    "unblocked": ("small6", 8, "A4"),
}
# Expect per-name streams. No relative ordering across different names is needed.
EVENTS = [
    [1, 1, 0, "A", "normal", "warning"],
    [1, 1, 0, "A", "warning", "critical"],
    [1, 1, 0, "A", "critical", "unavailable"],
    [1, 1, 1, "B", "normal", "warning"],
    [1, 1, 1, "B", "warning", "normal"],
    [1, 1, 0, "A", "unavailable", "critical"],
    [1, 1, 0, "A", "critical", "normal"],
    [1, 2, 0, "A", "normal", "warning"],
    [1, 4, 0, "C", None, "warning"],
    [1, 5, 0, "C", "warning", "critical"],
    [1, 6, 0, "C", "critical", "removed"],
    [1, 7, 2, "A", "warning", "removed"],
    [1, 8, 0, "A", None, "warning"],
    [2, 1, 0, "A", None, "warning"],
    [2, 2, 0, "A", "warning", "normal"],
]


def check(ok, detail):
    if not ok:
        raise ValueError(detail)


def plan(exe):
    return {
        "schema": "kubio.m33.manual.v1",
        "kubio_sha256": hashlib.sha256(exe.read_bytes()).hexdigest(),
        "sources": {
            f: hashlib.sha256((ROOT / f).read_bytes()).hexdigest()
            for f in ("demo.py", "manual_audit.py", "manual.toml.in")
        },
        "contracts": CONTRACTS,
        "transitions": EVENTS,
        "cap_s": 30,
        "estimated_s": {"prepare": 2, "no_queries": 10, "other": 5, "cleanup": 1},
        "expect": "No reads from initial handshake through refused A and verified B. Deadlines at 6, 3 and 0 seconds remaining. Up to 1s integer UTC tolerance, delivery within 1500ms. Elapsed us monotonic. Stop on missing events, wrong peer or unexpected results. No public certificates.",
    }


def risk(left, failed, critical=3, warning=6):
    if left <= 0:
        return "unavailable", ["expired"]
    if left <= critical:
        return "critical", ["imminent"]
    if left <= warning:
        return "warning", ["expiring"]
    return ("warning", ["replacement_failed"]) if failed else ("normal", [])


def views(d):
    samples = d["views"]
    check(set(samples) == set(VIEWS), "samples")
    live = {}
    discarded = set()
    for name, (config, generation, alpha) in VIEWS.items():
        previous = {} if name in ("restart", "blocked") else live
        live = {}

        v = samples[name]
        cfg = d["config"][config]
        m = v["metrics"]
        check(v["generation"] == generation, name + " generation")
        times = {r["observed_at"] for r in v["rows"]}
        at = times.pop()
        check(
            not times and v["begin_ms"] // 1000 <= at <= v["end_ms"] // 1000,
            name + " common UTC",
        )
        expected = []
        end_times = []
        series = {}
        for i, (k, row) in enumerate(zip(cfg["order"], v["rows"], strict=True)):
            host = HOST[k.upper()]
            check(row["host"] == host and row["site"] == i, name + " attribution")
            check(
                row["retry_margin_seconds"]
                is row["retry_at"]
                is row["renew_at"]
                is None,
                "no schedules",
            )
            if k.islower():
                check(
                    row["source"] == "off"
                    and row["risk"] == "off"
                    and not row["available"]
                    and not row["fingerprint_sha256"]
                    and not row["risk_reasons"],
                    "off",
                )
                continue
            x = d["leaves"][alpha if k == "A" else k]
            end_times.append(x["end"])
            left = x["end"] - at
            failed = name == "bad" and k == "B"
            level, why = risk(left, failed, cfg["critical"], cfg["warning"])
            check(
                row["source"] == "manual"
                and row["not_before"] == x["start"]
                and row["not_after"] == x["end"]
                and row["fingerprint_sha256"] == x["fp"],
                name + " candidate",
            )
            check(
                row["available"] == (x["start"] <= at < x["end"])
                and row["remaining_seconds"] == max(0, left)
                and row["consecutive_failures"] == int(failed),
                name + " validity",
            )
            check(
                row["risk"] == level
                and row["risk_reasons"] == why
                and row["action"] == ("none" if not why else "replace_pair"),
                name + " severity",
            )
            tags = f'{{site="{i}",source="manual"}}'
            series["certificate_risk" + tags] = RANK[level]
            live[host] = m["certificate_identity" + tags]
            check(
                1 <= live[host] < 2**53
                and live[host] not in discarded
                and previous.get(host, live[host]) == live[host],
                "current monitor identity",
            )
            check(
                m["certificate_not_after_seconds" + tags] == x["end"],
                "expiration gauge",
            )
            if why:
                expected.append((-RANK[level], x["end"], host, level))
        discarded.update(previous[h] for h in previous.keys() - live.keys())
        check(
            len(set(live.values())) == len(live)
            and all(live[h] not in discarded for h in live),
            "site replacement",
        )
        check(
            sum(k.startswith("certificate_identity{") for k in m) == len(live),
            "identity count",
        )
        expected.sort()
        problems = [b[2] for b in expected]
        check(v["minimum"] == min(end_times), name + " earliest")
        check(
            v["check"] == (min(2, -expected[0][0]) if expected else 0), name + " exit"
        )
        check(
            v["summary"]
            == {
                "total": len(cfg["order"]),
                "problems": len(expected),
                "generation": generation,
                "monitored": len(end_times),
                "first_site": next(
                    (
                        r["site"]
                        for r in v["rows"]
                        if problems and r["host"] == problems[0]
                    ),
                    None,
                ),
            },
            name + " counts",
        )
        check(
            v["order"][: len(expected)] == [[b[2], b[3]] for b in expected]
            and v["problems"] == problems,
            name + " urgency",
        )
        check(
            {k: m[k] for k in m if k.startswith("certificate_risk{")} == series,
            name + " current series",
        )
        check(
            not any(
                "retry_margin_seconds{" in k or "retry_at_seconds{" in k or ".test" in k
                for k in m
            ),
            name + " label safety",
        )
        check(not any(m[k] for k in m if k.startswith("acme_")), "unrequested order")
        if config != "small6":
            check(m["certificate_event_drops_total"] == 0, name + " drops")
    check(
        samples["initial"]["check"] == 0
        and samples["short"]["check"] == samples["chain"]["check"] == 2,
        "short leaf",
    )
    check(
        samples["insert"]["problems"] == [HOST["C"], HOST["A"]]
        and samples["urgent"]["check"] == 2,
        "reorder",
    )
    check(d["operator"] == [True] * 3 and d["stopped"] == [True] * 3, "operator")
    check(
        d["invalid_bundle"][0] != 0
        and d["invalid_bundle"][1]
        and all(d["invalid_policy"]),
        "failed operations",
    )
    check(
        d["changes"]
        == {
            k: {"generation": 8 if k == "blocked" else 1, "changed": int(k != "same")}
            for k in ["short", "same", "chain", "restored", "blocked"]
        },
        "batch",
    )
    check(
        [
            samples[k]["rows"][0]["version"]
            for k in ["initial", "bad", "short", "same", "chain", "restored"]
        ]
        == [1, 1, 2, 2, 3, 4],
        "chain-only version",
    )
    check(
        samples["short"]["rows"][1]["failure_reason"] == "key_mismatch",
        "historical failure",
    )
    check(
        samples["blocked"]["metrics"]["certificate_event_drops_total"] > 0
        and samples["blocked"]["check"] == 1
        and samples["unblocked"]["check"] == 0,
        "blocked log",
    )
    count = "certificate_recoveries_total"
    check(
        len(
            {
                samples[k]["metrics"][count]
                for k in ["urgent", "refused", "disable", "delete", "readd"]
            }
        )
        == 1,
        "retirement never counts as recovery",
    )
    check(
        samples["relax"]["metrics"][count] == samples["restart"]["metrics"][count] + 1,
        "policy recovery",
    )
    check(
        d["cli_errors"]
        == {
            k: 64 if k == "arguments" else 3
            for k in [
                "absent",
                "arguments",
                "malformed",
                "starting",
                "draining",
                "old",
                "oversize",
            ]
        },
        "communication",
    )


def timeline(d):
    observed = []
    for e in d["logs"]:
        k = next(k for k, h in HOST.items() if h == e["host"])
        removed = e["event"] == "certificate_unmonitored"
        observed.append(
            [
                e["instance"],
                e["generation"],
                e["site"],
                k,
                e["previous"],
                "removed" if removed else e["risk"],
            ]
        )
        if removed:
            check(e["previous_generation"] + 1 == e["generation"], "removed generation")
        else:
            check(
                e["retry_margin_seconds"] is None
                and e["version"] >= 1
                and e["at"] == e["at_ms"] // 1000,
                "event payload",
            )
    for key in HOST:
        check(
            [e for e in observed if e[3] == key] == [e for e in EVENTS if e[3] == key],
            "transitions " + key,
        )
    start, end = d["gap_start"], d["gap_end"]
    check(
        all(c["end"] <= start or c["start"] >= end for c in d["calls"]),
        "unexpected control read",
    )
    alarms = [e for e in d["logs"] if start < e["received_us"] < end]
    check(len(alarms) == 3, "no-query alarms")
    deadlines = []
    for seconds, e in zip((6, 3, 0), alarms, strict=True):
        expiry = d["leaves"]["A1"]["end"]
        left = expiry - e["at"]
        lag = e["received_ms"] - e["at_ms"]
        check(
            0 <= seconds - left <= 1
            and 0 <= lag <= 1500
            and e["remaining_seconds"] == max(0, left),
            "boundary",
        )
        check((e["risk"], e["risk_reasons"]) == risk(left, False), "boundary cause")
        check(e["received_us"] <= d["peers"][e["risk"]]["start"], "client after event")
        for label in ("expired", "repeat"):
            check(
                d["views"][label]["metrics"][
                    'certificate_transitions_total{risk="' + e["risk"] + '"}'
                ]
                == 1,
                "counter",
            )
        deadlines.append(
            {
                "risk": e["risk"],
                "remaining": left,
                "at_ms": e["at_ms"],
                "delivery_ms": lag,
            }
        )
    return deadlines


def peers(d):
    for name, cert in {
        "initial": "A1",
        "warning": "A1",
        "critical": "A1",
        "other": "B",
        "kept": "B",
        "short": "A2",
        "chain": "A2",
        "restored": "A3",
        "relax": "A3",
        "blocked": "A4",
    }.items():
        client = d["peers"][name]
        leaf = d["leaves"][cert]
        check(
            client["result"] == "verified"
            and client["host"] == HOST[cert[0]]
            and client["fingerprint"] == leaf["fp"]
            and leaf["start"] <= client["utc"] // 1000 < leaf["end"]
            and not client["resumed"]
            and client["matched"]
            and client["status"] == 200
            and client["alpn"] == "http/1.1",
            name + " TLS",
        )
    for name in ("unavailable", "bad", "disabled", "deleted"):
        c = d["peers"][name]
        check(
            c["result"] == "refused"
            and c["host"] == HOST["C" if name == "disabled" else "A"],
            name + " refusal",
        )
    check(d["peers"]["unavailable"]["utc"] >= d["leaves"]["A1"]["end"] * 1000, "expiry")


def evaluate(d):
    check(d["elapsed_us"] < 30_000_000, "budget")
    silent = timeline(d)
    views(d)
    peers(d)
    return {
        "silent_transitions": silent,
        "events": len(d["logs"]),
        "verified": sum(e["result"] == "verified" for e in d["peers"].values()),
        "dropped_under_pressure": d["views"]["blocked"]["metrics"][
            "certificate_event_drops_total"
        ],
        "passed": list(CONTRACTS),
    }


def audit(path):
    data = json.loads(path.read_text())
    spec = json.loads(path.with_suffix(".plan.json").read_text())
    check(
        spec["contracts"] == CONTRACTS
        and spec["transitions"] == EVENTS
        and spec["kubio_sha256"] == data["kubio_sha256"],
        "plan",
    )
    for f, h in spec["sources"].items():
        check(hashlib.sha256((ROOT / f).read_bytes()).hexdigest() == h, "source " + f)
    result = evaluate(data)
    cases = {
        "missing_critical": lambda x: x["logs"].pop(1),
        "duplicate": lambda x: x["logs"].append(x["logs"][0]),
        "wrong_site": lambda x: x["logs"][0].update(site=1),
        "false_recovery": lambda x: x["views"]["delete"]["metrics"].update(
            certificate_recoveries_total=99
        ),
        "missed_expiry": lambda x: x["views"]["expired"]["rows"][0].update(
            risk="normal"
        ),
        "stale_leaf": lambda x: x["peers"]["restored"].update(
            fingerprint=x["leaves"]["A2"]["fp"]
        ),
        "lost_observation": lambda x: x["views"]["blocked"]["metrics"].update(
            certificate_event_drops_total=0
        ),
    }
    for name, change in cases.items():
        copy = deepcopy(data)
        change(copy)
        try:
            evaluate(copy)
        except ValueError:
            continue
        raise ValueError("missed mutation " + name)
    result["mutations"] = list(cases)
    return result
