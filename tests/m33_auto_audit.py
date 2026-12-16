"""Compute expected risk from CA, wall time, old leaf and job evidence."""

import json
from copy import deepcopy

import m32_auto_audit as prior
from m32_auto_audit import check, first, fp

GRACE = 2
LANES = ("early", "late", "disk")
LEVEL = {"normal": 0, "warning": 1, "critical": 2, "unavailable": 3, "preparing": 4}
CONTRACTS = {
    "CA01": "Pending and active first issuance have no expiry, no margin and no expired signal.",
    "CA02": "Grace expires on all five names in one uninterrupted wait, despite three reloads and one queued permit.",
    "CA03": "Verified first delivery resolves missing-leaf risk, no additional CA orders.",
    "CA04": "Restart with the saved certificate is normal and does not emit a fabricated clear event.",
    "CA05": "First API failure generates local warning without status polls and serves F1.",
    "CA06": "Two reloads retain signed schedule margin and do not repeat warning.",
    "CA07": "First API retry can succeed before expiry with no service loss.",
    "CA08": "Second API failure immediately enters critical before expiry when the retry cannot fit.",
    "CA09": "Expiry without polls changes critical to unavailable, never normal.",
    "CA10": "The expired SNI rejects a new TLS handshake while the local SNI remains normal.",
    "CA11": "Clearing the retry field when an order starts cannot clear the risk.",
    "CA12": "Post-expiry publication recovers the same instance, followed by verified delivery.",
    "CA13": "A validated order rejected during storage emits a warning and leaves F1 active.",
    "CA14": "Storage repair resolves the incident on F2 and retains failure history.",
    "CA15": "Normal short-lived certificates and normal subsequent renewals emit no unresolved-failure alert.",
    "CA16": "Each snapshot agrees with a risk oracle and metrics including optional margin.",
    "CA17": "No duplicate or misattributed transitions. Recovery counted once per renewal incident.",
    "CA18": "No late transition from the removed site. Clean socket shutdown during in-flight renewal.",
}


def facts(r, now, *, awaiting=False):
    """Only used on known M32/M33 automatic credentials and short waits."""
    expiry = r["not_after"]
    retry = r["retry_at"]
    margin = None if expiry is None or retry is None else expiry - retry
    remaining = None if expiry is None else max(0, expiry - now)
    available = expiry is not None and r["not_before"] <= now < expiry
    if expiry is None:
        level = "preparing" if awaiting else "unavailable"
    elif not available:
        level = "unavailable"
    else:
        lifetime = expiry - r["not_before"]
        if (margin is not None and margin <= 0) or remaining <= min(
            259200, lifetime // 12
        ):
            level = "critical"
        elif r["consecutive_failures"] or remaining <= min(1209600, lifetime // 6):
            level = "warning"
        else:
            level = "normal"
    return {
        "remaining_seconds": remaining,
        "available": available,
        "retry_margin_seconds": margin,
        "risk": level,
    }


def replay(path):
    """Derive facts only from frozen inputs. These are not observed M32 alerts."""
    raw = json.loads(path.read_text())
    reports = {}
    for lane in LANES:
        prior.verify(lane, raw[lane])
        reports[lane] = {}
        for label, event in raw[lane]["events"].items():
            r = first(event)
            if r["not_after"] is None or r["source"] != "acme":
                continue
            timestamp = event["utc"]
            result = facts(r, timestamp)
            check(result["available"] == r["available"], "historical validity")
            reports[lane][label] = {
                "utc": timestamp,
                "not_after": r["not_after"],
                "retry_at": r["retry_at"],
                **result,
            }
    d = reports["late"]
    for name, level, rem, margin in [
        ("retry1", "warning", 8, 3),
        ("retry2", "critical", 3, -7),
        ("expired", "unavailable", 0, -7),
        ("recovered", "normal", 23, None),
    ]:
        c = d[name]
        check(
            (c["risk"], c["remaining_seconds"], c["retry_margin_seconds"])
            == (level, rem, margin),
            "frozen " + name,
        )
    check(
        d["retry2"]["not_after"] == 1797407994
        and d["retry2"]["retry_at"] == 1797408001,
        "source timestamps",
    )
    for label in ("early", "disk"):
        check(
            reports[label]["retry1"]["risk"] == "warning"
            and reports[label]["recovered"]["risk"] == "normal",
            "historical recovery",
        )
    return {
        "lanes": reports,
        "evaluated": sum(map(len, reports.values())),
        "local_events_observed": False,
    }


def snapshots(row):
    for label, e in row["events"].items():
        r = first(e)
        t = r["observed_at"]
        check(0 <= e["utc"] - t <= 1, "snapshot clock")
        for item in e["certificates"]:
            check(item["observed_at"] == t, "one observation clock")
            for k, v in facts(item, t, awaiting=label == "held").items():
                check(item[k] == v, f"{label} {k}")
            if item["risk"] in ("critical", "unavailable", "warning"):
                check(item["risk_reasons"], "diagnosis")
            if item["risk"] == "normal":
                check(
                    item["action"] == "none" and item["risk_reasons"] == [],
                    "stale risk",
                )
            if item["consecutive_failures"]:
                check("renewal_failed" in item["risk_reasons"], "missing failure")
                check(
                    item["action"]
                    == (
                        "check_storage"
                        if item["failure_stage"] == "storage"
                        else "check_acme"
                    ),
                    "remediation",
                )
        m = e["extra"]
        check(m["event_drops_total"] == 0, "lost log event")
        if r["source"] == "acme":
            # Separate calls can legitimately straddle a second boundary.
            choices = {
                LEVEL[facts(r, now, awaiting=label == "held")["risk"]]
                for now in range(t, e["utc"] + 1)
            }
            check(m["risk"] in choices, "metric risk")
            for field in ("not_after", "retry_at", "retry_margin"):
                check(
                    m.get(field + "_seconds")
                    == r[field if field != "retry_margin" else "retry_margin_seconds"],
                    "metric " + field,
                )


def subset(row, frame, *, since=None):
    return [
        i
        for i in row["log"]
        if i["instance"] == frame["instance"] and (since is None or i["ms"] >= since)
    ]


def transition(log, name):
    return [i for i in log if i.get("risk") == name]


def no_poll(row, since, until):
    check(
        since < until
        and not any(
            since <= c["ms"] <= until
            for c in row["calls"]
            if c["op"] in ("status", "metrics")
        ),
        "queried before alert",
    )


def issuance(row):
    e = row["events"]
    held = e["held"]
    check(
        {r["risk"] for r in held["certificates"][:-1]} == {"preparing"},
        "first issuance",
    )
    check(
        e["issued"]["extra"]["to_unavailable"]
        == e["issued"]["extra"]["recoveries_total"]
        == 5,
        "first issuance transition count",
    )
    check(
        all(not r["failures"] for r in e["reloaded"]["certificates"]),
        "pending permit is not failure",
    )
    for index in range(5):
        events = [i for i in subset(row, held) if i["site"] == index]
        delayed = transition(events, "unavailable")
        check(len(delayed) == 1, "missed initial timeout")
        alarm = delayed[0]
        check(
            alarm["generation"] == 4
            and "issuance_overdue" in alarm["risk_reasons"]
            and alarm["remaining_seconds"] is None
            and alarm["retry_margin_seconds"] is None,
            "unissued",
        )
        check(
            GRACE * 1000 - 50 <= alarm["ms"] - row["starts"][0] <= GRACE * 1000 + 1200,
            "grace timer",
        )
        no_poll(row, held["clients"][-1]["end_ms"], alarm["ms"])
        clears = [i for i in transition(events, "normal") if i["ms"] > alarm["ms"]]
        check(
            len(clears) == 1
            and clears[0]["previous"] == "unavailable"
            and clears[0]["version"] == 1,
            "initial clear",
        )
    return [i["ms"] for i in transition(subset(row, held), "unavailable")]


def trace(row, lane):
    e = row["events"]
    start = e["start"]
    recovered = e["recovered"]
    initial = first(start)
    fresh = first(recovered)
    expiry = initial["not_after"]
    log = subset(row, start, since=start["clients"][-1]["end_ms"])
    for item in row["log"]:
        check(item["host"] == "issued" + str(item["site"]) + ".test", "wrong host")
        check(
            abs(item["at_ms"] // 1000 - item["at"]) <= 1
            and -5 <= item["received_utc_ms"] - item["at_ms"] <= 1000,
            "delivery delay",
        )
    check(all(item["site"] == 0 for item in log), "other site incident")
    check(start["extra"]["recoveries_total"] == 0, "stale recovery")
    check(
        not any(
            i["event"] == "certificate_risk" and i["ms"] < start["ms"]
            for i in subset(row, start)
        ),
        "normal startup alert",
    )
    risks = [i for i in log if i["event"] == "certificate_risk" and i["risk"] in LEVEL]
    phases = [i for i in log if i["event"] == "certificate_job"]
    steps = [i["phase"] for i in phases]
    expected = ["begin", "failure"] * (2 if lane == "late" else 1) + [
        "begin",
        "publish",
    ]
    if lane != "late":
        # M32 holds a further normal renewal and then retires/stops its owner.
        expected.append("begin")
    check(steps == expected, "order lifecycle")
    if lane == "late":
        check(
            [i["risk"] for i in risks]
            == ["warning", "critical", "unavailable", "normal"],
            "late sequence",
        )
    else:
        check(
            [i["risk"] for i in risks]
            in (["warning", "normal"], ["warning", "critical", "normal"]),
            "pre-expiry sequence",
        )
    for grade in LEVEL:
        check(
            recovered["extra"]["to_" + grade] == len(transition(risks, grade)),
            "transition count " + grade,
        )
    previous = "normal"
    for item in risks:
        check(item["previous"] == previous, "old severity")
        previous = item["risk"]
        clear = previous == "normal"
        cert = fresh if clear else initial
        check(item["version"] == cert["version"], "transition identity")
        check(
            item["remaining_seconds"] == max(cert["not_after"] - item["at"], 0),
            "transition remaining",
        )
        if not clear:
            check("renewal_failed" in item["risk_reasons"], "reason")
            if previous == "critical" and lane != "late":
                check(
                    0
                    < item["remaining_seconds"]
                    <= (expiry - initial["not_before"]) // 12
                    and "imminent" in item["risk_reasons"],
                    "pre-expiry escalation",
                )
        expected_generation = 1 if lane == "disk" or item["risk"] == "warning" else 3
        check(item["generation"] == expected_generation, "wrong generation")
    warning = risks[0]
    failed = first(e["retry1"])
    check(
        warning["retry_margin_seconds"] == expiry - failed["retry_at"] > 0
        and 0 <= warning["at"] - failed["last_failure"] <= 1,
        "first warning",
    )
    no_poll(
        row,
        e["writing" if lane == "disk" else "start"]["clients"][-1]["end_ms"],
        warning["ms"],
    )
    check(
        first(e["retrying"])["retry_at"] is None
        and first(e["retrying"])["state"] == "renewing"
        and first(e["retrying"])["consecutive_failures"]
        == failed["consecutive_failures"] + (lane == "late"),
        "retry state",
    )
    check(
        fresh["last_failure"] == first(e["retrying"])["last_failure"]
        and fresh["last_failure"] is not None
        and fresh["risk"] == "normal",
        "resolved history",
    )
    check(
        recovered["extra"]["recoveries_total"]
        == start["extra"]["recoveries_total"] + 1,
        "one recovery",
    )
    if lane == "late":
        urgent, lost = risks[1:3]
        blocked = first(e["retry2"])
        check(
            urgent["retry_margin_seconds"]
            == lost["retry_margin_seconds"]
            == expiry - blocked["retry_at"]
            < 0,
            "negative retry margin",
        )
        check(
            0 <= urgent["at"] - blocked["last_failure"] <= 1
            and urgent["remaining_seconds"] > 0,
            "immediate critical",
        )
        check(
            "retry_at_or_after_expiry" in urgent["risk_reasons"]
            and "expired" in lost["risk_reasons"],
            "cause",
        )
        check(0 <= lost["at"] - expiry <= 1, "expiry timer")
        no_poll(row, e["backoff"]["clients"][-1]["end_ms"], urgent["ms"])
        no_poll(row, e["retry2"]["clients"][-1]["end_ms"], lost["ms"])
    elif lane == "early":
        check(
            not any(x.get("previous") == "unavailable" for x in subset(row, start)),
            "false outage",
        )
        check(
            not any(x["ms"] > e["removed"]["ms"] for x in log)
            and e["removed"]["extra"]["recoveries_total"]
            == recovered["extra"]["recoveries_total"],
            "late completion",
        )
    publish = next(x for x in phases if x["phase"] == "publish")
    begin = [x for x in phases if x["phase"] == "begin" and x["ms"] < publish["ms"]][-1]
    check(
        publish["version"] == fresh["version"]
        and abs(publish["at"] - fresh["last_success"]) <= 1,
        "publish",
    )
    check(
        begin["at_ms"]
        <= e["retrying"]["clients"][0]["begin_utc_ms"]
        <= publish["at_ms"]
        and risks[-1]["at_ms"] >= publish["at_ms"] - 1,
        "no premature recovery",
    )
    client = recovered["clients"][0]
    check(
        publish["at_ms"] <= client["handshake_utc_ms"] <= client["end_utc_ms"]
        and client["begin_ms"] <= client["handshake_ms"] <= client["end_ms"],
        "delivery after publication",
    )
    # Keep server generation, local log receipt and external response clocks separate.
    return {
        "expires": expiry,
        "first_failure": failed["last_failure"],
        "lead_s": {i["risk"]: i["remaining_seconds"] for i in risks[:-1]},
        "retry_margin_s": {i["risk"]: i["retry_margin_seconds"] for i in risks[:-1]},
        "retry_begin_ms": begin["at_ms"],
        "publish_ms": publish["at_ms"],
        "clear_ms": risks[-1]["at_ms"],
        "verified_handshake_ms": client["handshake_utc_ms"],
        "verified_response_ms": client["end_utc_ms"],
        "risk_at_ms": {i["risk"]: i["at_ms"] for i in risks},
        "risk_receipt_ms": {i["risk"]: i["received_utc_ms"] for i in risks},
        "max_log_delivery_ms": max(i["received_utc_ms"] - i["at_ms"] for i in log),
    }


def verify(lane, row):
    if "error" in row:
        raise ValueError(lane + " " + row["error"])
    observations = prior.verify(lane, row)
    snapshots(row)
    observations.update(timeline=trace(row, lane))
    if lane == "early":
        observations["grace_events_ms"] = issuance(row)
    return observations


def audit(path):
    data = json.loads(path.read_text())
    spec = json.loads(path.with_suffix(".plan.json").read_text())
    check(
        spec["invariants"] == CONTRACTS
        and spec["grace_s"] == GRACE
        and spec["m32_regression"] == prior.CONTRACTS,
        "sealed contracts",
    )
    observed = {lane: verify(lane, data[lane]) for lane in LANES}

    def changes(row, name):
        return transition(row["log"], name)[-1]

    mutations = {
        "margin-sign": lambda r: first(r["events"]["retry2"]).update(
            retry_margin_seconds=abs(
                first(r["events"]["retry2"])["retry_margin_seconds"]
            )
        ),
        "missed-critical": lambda r: r["log"].remove(changes(r, "critical")),
        "premature-clear": lambda r: first(r["events"]["retrying"]).update(
            risk="normal"
        ),
        "duplicate-alert": lambda r: r["log"].append(changes(r, "critical")),
        "misattribution": lambda r: changes(r, "critical").update(host="issued1.test"),
        "unchanged-leaf": lambda r: first(r["events"]["recovered"]).update(
            fingerprint_sha256=fp(r["events"]["start"])
        ),
    }
    for name, alter in mutations.items():
        altered = deepcopy(data["late"])
        alter(altered)
        try:
            verify("late", altered)
        except ValueError:
            continue
        raise ValueError("undetected " + name)
    # Synthetic equality on a copy of a real certificate with ample time left.
    # The adjacent +1s retry margin remains a warning.
    equality = deepcopy(first(data["late"]["events"]["retry1"]))
    equality["retry_at"] = equality["not_after"]
    exact = facts(equality, equality["observed_at"])
    check(
        exact["retry_margin_seconds"] == 0 and exact["risk"] == "critical",
        "equality oracle",
    )
    altered = deepcopy(data["late"])
    wrong = altered["events"]["retry1"]
    first(wrong).update(
        retry_at=equality["not_after"], retry_margin_seconds=0, risk="warning"
    )
    wrong["extra"].update(
        retry_at_seconds=equality["not_after"], retry_margin_seconds=0
    )
    try:
        snapshots(altered)
    except ValueError as error:
        check(str(error) == "retry1 risk", "equality mutation")
    else:
        raise ValueError("undetected retry equality")
    equality["retry_at"] -= 1
    check(
        facts(equality, equality["observed_at"])["risk"] == "warning", "adjacent oracle"
    )
    return {
        "passed": list(CONTRACTS),
        "observed": observed,
        "mutations": [*mutations, "retry-equals-expiry"],
        "synthetic_equal": exact,
    }
