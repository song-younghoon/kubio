"""Reconcile proxy health observations, peer EOFs and independent client receipts."""

from collections import Counter


def require(value, label):
    if not value:
        raise ValueError(label)


def peak(probes):
    points = []
    for row in probes:
        points.extend(((row["rx_us"], 1), (row["peer_close_us"], -1)))
    maximum = active = 0
    for _, change in sorted(points):
        active += change
        maximum = max(maximum, active)
    return maximum


def verify(arm, run):
    require(run["check_exit"] == run["exit"] == 0 and not run["errors"], "lifecycle")
    events, state = run["events"], run["snapshots"]
    phases = run["phases"]
    clients, origins = run["clients"], run["origins"]
    require(
        Counter(row["id"] for row in clients if row["status"] == 200)
        == Counter(row["id"] for row in origins if row["id"]),
        "missing or duplicate receipt",
    )
    calls = {row["id"]: row for row in origins if row["id"]}
    require(
        [row["id"] for row in clients] == list(range(1, len(clients) + 1)), "client ids"
    )
    for row in clients:
        if row["status"] == 200:
            call = calls[row["id"]]
            require(
                call["status"] == 200
                and row["target"] == call["target"]
                and row["start_us"]
                <= call["rx_us"]
                <= call["header_us"]
                <= row["end_us"],
                "response vs origin",
            )
        else:
            require(
                row["label"] == "all"
                and row["status"] == 503
                and row["id"] not in calls,
                "all down",
            )
    for row in origins:
        require(row["accept_us"] <= row["rx_us"] <= row["close_us"], "origin time")
        if row["id"] == 0:
            require(row["mode"] == phases[row["phase"]][row["target"]], "probe mode")
    for row in state.values():
        if arm == "X":
            require(
                row["generation"] == 1
                and row["active_probes"] <= 2
                and row["upstream_waiting"] == 0,
                "probe bound",
            )
        else:
            current = {"A": True, "B": True}
            for event in events:
                if event["us"] <= row["us"]:
                    current[event["target"]] = event["healthy"]
            require(row["targets"] == [list(current.values())], "Caddy event trace")

    def check(label, expected="AB"):
        rows = [row for row in clients if row["label"] == label]
        require(
            state[label]["targets"] == [[k in expected for k in "AB"]], label + " state"
        )
        require(
            len(rows) == 4 and {r["target"] for r in rows} == (set(expected) or {""}),
            label + " routing",
        )
        require(
            all(r["start_us"] >= state[label]["us"] for r in rows),
            label + " snapshot order",
        )
        return rows

    def probes(phase):
        rows = [
            r
            for r in origins
            if not r["id"] and r["target"] == "A" and r["phase"] == phase
        ]
        require(rows, phase + " probes")
        return rows

    check("ready")
    for n in "AB":
        require(
            sum(
                r["phase"] == "ready"
                and r["target"] == n
                and not r["id"]
                and r["status"] == 200
                for r in origins
            )
            >= 2,
            "fast probes",
        )
    cycles = []
    for index in range(1, 4):
        slow, back = f"slow{index}", f"back{index}"
        rows = probes(slow)
        first = rows[0]
        begin = first["rx_us"]
        previous = check(slow + "-before")
        last = max(r["end_us"] for r in previous if r["target"] == "A")
        check(slow, "B")
        check(slow + "-late", "B")
        check(back)
        down = state[slow]["us"]
        require(
            begin < last < down < first["late_us"] <= state[slow + "-late"]["us"],
            "last success, exclusion and late completion",
        )
        require(
            400_000 <= down - begin <= 750_000 and len(rows) >= 2, "exclusion window"
        )
        for row in rows:
            require(
                "header_us" not in row
                and 400_000 <= row["peer_close_us"] - row["rx_us"] <= 750_000
                and row["peer_close_us"] < row["late_us"],
                "peer deadline and late attempt",
            )
        active = peak(rows)
        require((active == 1 if arm == "X" else active >= 2), "scheduling overlap")
        (held,) = [
            r for r in clients if r["label"] == f"held{index}" and r["target"] == "A"
        ]
        normal = calls[held["id"]]
        duration = held["end_us"] - held["start_us"]
        require(
            500_000 < duration < 4_000_000
            and normal["rx_us"] < begin
            and normal["header_us"] > down,
            "ordinary request independent",
        )
        start = phases[back]["us"]
        recovered = state[back + "-first"]["us"]
        settled = state[back]["us"]
        require(start <= recovered <= settled <= start + 2_000_000, "restoration")
        require(
            state[slow + "-repeat"]["targets"] == [[False, True]]
            and state[back + "-first"]["targets"] == [[True, True]],
            "repeat and first recovery",
        )
        if arm == "X":
            old, mid, after = [
                state[k] for k in (slow + "-before", slow + "-repeat", back)
            ]
            require(
                old["upstream_in_use"] == state[slow]["upstream_in_use"] == 1
                and after["upstream_in_use"] == 0,
                "permits",
            )
            require(
                mid["probe_timeouts_total"] - old["probe_timeouts_total"]
                == len(rows)
                == mid["probe_failures_total"] - old["probe_failures_total"],
                "one count per expiry",
            )
            require(
                after["health_down_total"] == old["health_down_total"] + 1
                and after["health_up_total"] == old["health_up_total"] + 1,
                "single transition",
            )
        cycles.append(
            {
                "ordinary_ms": duration / 1000,
                "ordinary_id": held["id"],
                "ordinary_status": held["status"],
                "receipts_A": 1,
                "last_A_ms": (last - begin) / 1000,
                "excluded_ms": (down - begin) / 1000,
                "peer_close_ms": (first["peer_close_us"] - begin) / 1000,
                "late_write_ms": (first["late_us"] - begin) / 1000,
                "peak_pending_headers": active,
                "deadline_closures": len(rows),
                "first_return_ms": (recovered - start) / 1000,
                "settled_ms": (settled - start) / 1000,
                "re_exclusions_after_first_return": sum(
                    e["target"] == "A"
                    and not e["healthy"]
                    and recovered <= e["us"] <= settled
                    for e in events
                ),
            }
        )

    for phase, code in (
        ("redirect", 302),
        ("error", 503),
        ("eof", None),
        ("silent", None),
    ):
        check(phase, "B")
        rows = probes(phase)
        require(
            all(r.get("status") == code for r in rows),
            phase + " expected health response",
        )
        if phase != "error":
            check(phase + "-back")
    first = probes("silent")[0]
    require(
        400_000 <= first["peer_close_us"] - first["rx_us"] <= 750_000, "silent timeout"
    )
    check("body")
    check("body-late")
    check("body-back")
    body = probes("body")
    first = body[0]
    require(
        first["header_us"]
        <= state["body"]["us"]
        < first["late_us"]
        <= state["body-late"]["us"],
        "body not needed",
    )
    require(
        all(
            r["status"] == 200 and r["header_us"] <= r["peer_close_us"] < r["late_us"]
            for r in body
        ),
        "body socket teardown",
    )
    require(
        all(r["end_us"] < first["late_us"] for r in clients if r["label"] == "body"),
        "route before body",
    )
    check("all", "")
    check("only", "B")
    check("restored")
    check("refused", "B")
    require(
        phases["refused"]["us"] <= run["refused_us"] <= state["refused"]["us"],
        "connection failure",
    )
    result = {
        "cycles": cycles,
        "body": {
            "header_to_up_ms": (state["body"]["us"] - first["header_us"]) / 1000,
            "header_to_peer_close_ms": (first["peer_close_us"] - first["header_us"])
            / 1000,
            "peak_pending_bodies": peak(body),
        },
        "all_down_status": 503,
        "other_failure_ms": {
            phase: (state[phase]["us"] - phases[phase]["us"]) / 1000
            for phase in ("redirect", "error", "eof", "silent", "refused")
        },
    }
    if arm == "X":
        last = state["refused"]
        require(
            last["probe_timeouts_total"]
            == sum(len(probes(f"slow{i}")) for i in range(1, 4))
            + len(probes("silent")),
            "timeouts not attributed to HTTP, EOF, refusal or body",
        )
        require(
            last["probe_failures_total"]
            > last["health_down_total"]
            == last["health_up_total"] + 1,
            "failure vs transition",
        )
        result["counters"] = {k: v for k, v in last.items() if k.endswith("_total")}
    return result


def audit(runs):
    require(set(runs) == set("CX"), "arms")
    return {arm: verify(arm, runs[arm]) for arm in "CX"}
