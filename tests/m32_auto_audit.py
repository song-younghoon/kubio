"""Replay certificate manager snapshots against independently verified TLS and CA events."""

import json
from copy import deepcopy

CONTRACTS = {
    "A01": "First delivery requires a valid chain and SAN. Pending names refuse regular TLS.",
    "A02": "Four simultaneous orders maximum with five pending names.",
    "A03": "Three reloads preserve challenge ownership. Exactly one valid order per name.",
    "A04": "Restart keeps F1 without issuing again and reuses the same ACME account.",
    "A05": "An unreachable API leaves F1 available, with a five-second backoff.",
    "A06": "Two reloads preserve the attempt count and retry deadline.",
    "A07": "Reconnection replaces F1 by a verified F2 before expiry.",
    "A08": "Continued outage backs off ten seconds and then refuses expired F1.",
    "A09": "Independent local SNI remains available at expiry.",
    "A10": "Recovery after expiry uses the same CA and account without a restart.",
    "A11": "An authorized renewal that cannot persist leaves the old bundle intact.",
    "A12": "Storage repair publishes a different verified leaf and resets failures.",
    "A13": "A late validation cannot reactivate a removed host.",
    "A14": "Shutdown with a renewal in progress releases the control socket.",
    "A15": "TLS-ALPN-01 validations are observed. Ordinary TLS never receives a challenge leaf.",
    "A16": "Metrics distinguish issuance, renewal, service availability and retry.",
}


def check(value, reason):
    if not value:
        raise ValueError(reason)


def first(event):
    return event["certificates"][0]


def fp(event):
    return first(event)["fingerprint_sha256"]


def cross(event, name):
    rows = event["certificates"]
    m = event["metrics"]
    check(len(rows) == len(event["clients"]), "client count")
    check(
        event["certificate_expires_seconds"] == min(r["not_after"] or 0 for r in rows),
        "earliest expiry",
    )
    for i, (r, c) in enumerate(zip(rows, event["clients"], strict=True)):
        check(r["site"] == c["site"] == i, "wrong site")
        check(r["source"] == ("local" if i == len(rows) - 1 else "acme"), "site source")
        leaf = r["fingerprint_sha256"]
        if not leaf:
            check(
                not r["available"]
                and not r["version"]
                and r["remaining_seconds"] is None,
                "absent leaf",
            )
        else:
            check(
                abs(r["remaining_seconds"] - max(0, r["not_after"] - event["utc"])) <= 1
                and r["available"] == (r["not_before"] <= c["utc"] < r["not_after"]),
                "validity",
            )
        if r["available"]:
            check(
                c["result"] == "verified"
                and not c["reused"]
                and c["status"] == 200
                and c["right_site"]
                and all(
                    c[k] == r[k]
                    for k in ("fingerprint_sha256", "not_before", "not_after")
                ),
                "TLS identity",
            )
        else:
            check(c["result"] == "rejected", "ineligible handshake")
    check(rows[-1]["available"], "independent SNI")
    r = first(event)
    for key, value in {
        "available": r["available"],
        "expired": r["remaining_seconds"] == 0,
        "pending": not fp(event),
        "working": r["state"] in ("issuing", "renewing"),
        "retry": r["state"] == "retry",
    }.items():
        check(m["certificate_" + key] == int(value), "metric " + key)
    f = event["files"]
    check(f["account_mode"] == 0o600 and f["same_account"], "private account")
    if name not in ("held", "reloaded"):
        check(f["bundle_mode"] == 0o600 and f["temp_files"] == 0, "atomic bundle")
        if name != "removed":
            check(fp(event) == f["leaf"], "disk vs memory")
    check(event["other_alpn"] == event["counts"]["http"] == 0, "challenge protocol")


def verify(lane, row):
    e = row["events"]
    check(
        row["same_account"] and row["same_authority"] and row["socket_gone"],
        "state cleanup",
    )
    check(row["stops"] == (2 if lane == "early" else 1), "stop count")
    last = -1
    for name, event in sorted(e.items(), key=lambda pair: pair[1]["ms"]):
        check(
            event["ms"] > last and event["config"] in row["config"],
            "clock or configuration",
        )
        last = event["ms"]
        cross(event, name)
    issued, start, failed, new = (
        e[k] for k in ("issued", "start", "retry1", "recovered")
    )
    n = 5 if lane == "early" else 1
    check(
        issued["counts"]["orders"]
        == issued["counts"]["valid"]
        == issued["metrics"]["acme_issue_success_total"]
        == n
        and issued["metrics"]["acme_issue_failure_total"] == 0
        and issued["counts"]["alpn"] >= n
        and all(r["available"] for r in issued["certificates"]),
        "verified challenge count",
    )
    check(
        start["generation"] == 1
        and start["instance"] == row["stops"]
        and start["counts"]["orders"] == n
        and fp(start) == fp(issued)
        and first(start)["available"]
        and first(start)["state"] == "scheduled"
        and start["files"]["directory_mode"] == 0o700,
        "first delivery",
    )
    check(
        len({event["certificates"][-1]["fingerprint_sha256"] for event in e.values()})
        == 1,
        "local continuity",
    )
    for cert in (first(start), first(new)):
        check(
            cert["renew_at"]
            == cert["not_after"] - (cert["not_after"] - cert["not_before"]) // 3,
            "renewal schedule",
        )
    f = first(failed)
    check(
        first(start)["renew_at"] <= f["last_failure"] < first(start)["not_after"]
        and f["state"] == "retry"
        and f["retry_at"] - f["last_failure"] == 5
        and f["consecutive_failures"] == 1
        and f["available"]
        and f["failure_reason"]
        and fp(start) == fp(failed)
        and f["version"] == first(start)["version"]
        and f["successes"] == first(start)["successes"]
        and failed["metrics"]["acme_renew_failure_total"] == 1
        and failed["metrics"]["acme_renew_success_total"] == 0,
        "retention on first failure",
    )
    if lane != "disk":
        back = e["backoff"]
        check(
            failed["drops"] > 0
            and f["failure_stage"] in ("account", "order")
            and back["generation"] == failed["generation"] + 2
            and all(
                first(back)[k] == f[k]
                for k in (
                    "attempts",
                    "retry_at",
                    "last_failure",
                    "failures",
                    "version",
                    "fingerprint_sha256",
                )
            )
            and back["counts"]["orders"] == n,
            "backoff preserved",
        )
    if lane == "early":
        for label, gen in [("held", 1), ("reloaded", 4)]:
            hold = e[label]
            states = [r["state"] for r in hold["certificates"][:-1]]
            check(
                hold["generation"] == gen
                and states.count("issuing") == 4
                and states.count("pending") == 1
                and not any(r["available"] for r in hold["certificates"][:-1])
                and hold["counts"]["orders"] == 4
                and hold["counts"]["valid"] == 0,
                "cap and shared order",
            )
        check(
            issued["generation"] == 4 and issued["instance"] != start["instance"],
            "restart",
        )
        check(
            row["removed_handshake"] == "rejected"
            and row["late_challenge_rejected"] >= 1
            and e["removed"]["generation"] == new["generation"] + 1
            and len(e["removed"]["certificates"]) == 1
            and e["removed"]["files"]["leaf"] == fp(new),
            "late validation",
        )
    elif lane == "late":
        second = first(e["retry2"])
        expired = e["expired"]
        check(
            second["consecutive_failures"] == 2
            and second["available"]
            and second["retry_at"] - second["last_failure"] == 10
            and second["last_failure"] >= f["retry_at"]
            and fp(e["retry2"]) == fp(start),
            "exponential backoff",
        )
        check(
            first(expired)["state"] == "retry"
            and fp(expired) == fp(start)
            and expired["clients"][0]["utc"] >= f["not_after"]
            and not first(expired)["available"]
            and first(expired)["retry_at"] == second["retry_at"]
            and expired["clients"][1]["result"] == "verified",
            "expired fallback",
        )
    else:
        check(
            first(e["writing"])["state"] == "renewing"
            and fp(e["writing"]) == fp(start)
            and f["failure_stage"] == "storage"
            and failed["files"]["directory_mode"] == 0o710
            and failed["counts"]["valid"] == 2
            and new["files"]["directory_mode"] == 0o700,
            "save failure after validation",
        )
        check(
            first(e["stopping"])["state"] == "renewing"
            and e["stopping"]["ms"] > new["ms"]
            and fp(e["stopping"]) == fp(new),
            "stop during renewal",
        )
    if lane != "late":
        check(
            first(e["renewing"])["state"] == "renewing"
            and fp(e["renewing"]) == fp(new),
            "subsequent renewal",
        )
    c = first(new)
    failures = 2 if lane == "late" else 1
    expected = n + 1 + int(lane == "disk")
    check(
        new["counts"]["orders"] == new["counts"]["valid"] == expected
        and new["counts"]["alpn"] > issued["counts"]["alpn"]
        and new["metrics"]["acme_renew_success_total"] == 1
        and new["metrics"]["acme_renew_failure_total"] == failures
        and c["version"] == f["version"] + 1
        and fp(new) != fp(start)
        and c["available"]
        and c["state"] == "scheduled"
        and c["retry_at"] is None
        and c["consecutive_failures"] == 0
        and new["generation"] == (1 if lane == "disk" else 3)
        and new["config"] == start["config"]
        and new["instance"] == start["instance"]
        and new["retired_generations"]
        == new["active_requests"]
        == new["upstream_waiting"]
        == new["upstream_in_use"]
        == 0,
        "recovery",
    )
    check(
        (new["clients"][0]["utc"] < f["not_after"]) == (lane != "late"),
        "recovery timing",
    )
    return {
        "first": fp(start),
        "recovered": fp(new),
        "failure_stage": f["failure_stage"],
        "first_expiry": f["not_after"],
        "failure_utc": f["last_failure"],
        "recovery_utc": new["clients"][0]["utc"],
        "recovered_minus_expiry_s": new["clients"][0]["utc"] - f["not_after"],
        "same_account": row["same_account"],
        "same_ca": row["same_authority"],
        "accepted_orders_to_recovery": new["counts"]["orders"],
        "validations_to_recovery": new["counts"]["valid"],
        "fresh_handshakes": sum(len(sample["clients"]) for sample in e.values()),
        "fd": [start["fd"], new["fd"]],
        "tasks": [start["runtime_tasks"], new["runtime_tasks"]],
    }


def audit(path):
    data = json.loads(path.read_text())
    plan = json.loads(path.with_suffix(".plan.json").read_text())
    check(plan["invariants"] == CONTRACTS, "plan")
    result = {lane: verify(lane, data[lane]) for lane in ("early", "late", "disk")}
    mutations = {
        "same-leaf": lambda e: first(e["recovered"]).update(
            fingerprint_sha256=fp(e["start"])
        ),
        "wrong-name": lambda e: e["issued"]["clients"][0].update(right_site=False),
        "lost-renewal": lambda e: e["recovered"]["counts"].update(valid=1),
        "generation": lambda e: e["recovered"].update(generation=1),
        "expired-accepted": lambda e: e["expired"]["clients"][0].update(
            result="verified"
        ),
        "restart-backoff": lambda e: first(e["backoff"]).update(attempts=0),
    }
    for name, edit in mutations.items():
        copy = deepcopy(data["late"])
        edit(copy["events"])
        try:
            verify("late", copy)
        except ValueError:
            continue
        raise ValueError("undetected " + name)
    return {"passed": list(CONTRACTS), "mutations": list(mutations), "observed": result}
