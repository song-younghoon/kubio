"""Offline join only. No server, converter, matcher or live fixture code."""

import itertools
from collections import Counter

from m27_reference import require


def join(cases, run, role):
    index = {}
    for row in run[role]:
        key = row["case"]
        require(
            key in cases and key not in index and row["number"] == cases[key]["number"],
            "bad " + role + " receipt link",
        )
        index[key] = row
    return index


def validate_server(arm, run, configs):
    require(
        run["exit"] == 0
        and not run["log_secret_hits"]
        and run["tls"] in ("TLSv1.2", "TLSv1.3"),
        arm + " transport",
    )
    acts = run["activations"]
    require(
        set(acts) == ({"1", "2", "3"} if len(configs) == 2 else {"1"}), "activations"
    )
    for n, cfg in enumerate(configs, 1):
        require(
            acts[str(n)]["sha256"] == cfg["input" if arm == "C" else "generated"],
            "activation bytes",
        )
    if arm == "X":
        idle = run["idle"]
        require(
            idle
            == {
                "generation": len(configs),
                "retired_generations": 0,
                "active_requests": 0,
                "upstream_in_use": 0,
                "upstream_waiting": 0,
                "reload_failure_total": int(len(configs) == 2),
            },
            "idle resource recovery",
        )
    if len(configs) == 2:
        for n in ["2", "3"]:
            act = acts[n]
            require(
                act["rejected"] == (n == "3") and not act["secret_hits"],
                "reload result",
            )
            if arm == "X":
                status = act["status"]
                require(
                    status["generation"] == 2
                    and status["reload_failure_total"] == int(n == "3"),
                    "generation isolation",
                )


def validate_connections(run, auth):
    clients = run["clients"]
    acts = run["activations"]
    sequence = [
        "alternate-one",
        "alternate-two",
        "alternate-denied",
        "alternate-return",
        "revoked-on-h1",
    ]
    require(
        len({clients[k]["port"] for k in sequence}) == 1
        and all(
            clients[a]["end"] <= clients[b]["start"]
            for a, b in itertools.pairwise(sequence)
        ),
        "one H1 session",
    )
    mux = ["parallel-one", "parallel-deny", "parallel-two"]
    require(
        len({clients[k]["port"] for k in mux}) == 1
        and [clients[k]["stream"] for k in mux] == [1, 3, 5],
        "one H2 session",
    )
    require(
        max(auth[k]["start"] for k in mux) < min(auth[k]["answer"] for k in mux)
        and clients[mux[2]]["end"]
        <= auth[mux[1]]["answer"]
        < clients[mux[1]]["end"]
        <= auth[mux[0]]["answer"],
        "overlapping reverse H2 completion",
    )
    sse = clients["events"]
    require(
        sse["first"]
        < clients["revoked-on-h1"]["start"]
        < clients["revoked-on-h1"]["end"]
        < acts["2"]["start"]
        < acts["2"]["end"]
        < sse["end"]
        < acts["3"]["start"],
        "stream ordering",
    )


def intended(c, mapping):
    result = {}
    if c["public"] or c["kind"] in ("empty", "missing"):
        return result
    for name in mapping.values():
        if name.endswith("-User") and c["kind"] in ("hop", "groups"):
            continue
        if name.endswith("-Groups") and c["kind"] == "user":
            continue
        result[name] = [c["slot"]]
    return result


def check_case(k, c, arm, data, auth, app, mapping):
    run = data[arm]
    ports = data["ports"]
    row = run["clients"][k]
    label = arm + " " + k + " "
    kind = c["kind"]
    protected = not c["public"] and kind != "other"
    invalid = kind in ("invalid", "duplicate-user", "duplicate-groups")
    expected = 200
    if kind == "other":
        expected = 200 if arm == "C" else 404
    elif not 200 <= c["auth_status"] < 300:
        expected = c["auth_status"]
    elif arm == "X" and invalid:
        expected = 502
    routed = expected == 200 and kind != "other"
    require(
        row["status"] == expected and row["number"] == c["number"],
        label + "status/number",
    )
    require(
        row["alpn"] == ("h2" if c["channel"] == "h2" else "http/1.1")
        and row["alias_count"] == (8 if arm == "X" and kind == "aliases" else 0),
        label + "transport",
    )
    require(
        run["activations"][str(c["attempt"])]["end"] <= row["start"] < row["end"],
        label + "ordering",
    )
    require(
        (auth is not None) == protected and (app is not None) == routed,
        label + "receipt count",
    )
    require(
        not row["secret_hits"]
        and not row["exposure"]
        and row["location_ok"]
        and row["challenge_ok"]
        and row["cookies_ok"]
        and row["set_cookie_count"] == (2 if expected == 302 else 0),
        label + "response fields",
    )
    require(
        row["markers"] == (12 if kind == "echo" and arm == "C" else 0),
        label + "response marker",
    )
    if expected in (401, 403, 302, 503):
        require(row["body"] == "denied", label + "denial bytes")
    if routed:
        want = (
            "sse"
            if c["channel"] == "sse"
            else ("empty" if c["method"] == "HEAD" else "ok")
        )
        require(row["body"] == want, label + "application bytes")
    if kind == "other" and arm == "C":
        require(row["body"] == "empty", label + "unmatched site")
    lower = row["start"]
    if auth:
        target = min(c["attempt"], 2)
        require(
            auth["source"] == target
            and auth["port"] == ports[f"auth{target}"]
            and auth["host_ok"]
            and auth["path_ok"]
            and auth["method"] == "GET"
            and not auth["bytes"]
            and not auth["chunked"],
            label + "GET input",
        )
        require(
            auth["authorization"] == int(c["authorization"])
            and auth["cookie"] == int(c["cookie"])
            and auth["cookie_ok"]
            and auth["authorization_ok"]
            and auth["forwarded"]
            == dict.fromkeys(["Method", "Uri", "Host", "Proto", "For"], True),
            label + "original inputs",
        )
        require(
            auth["session"] == c["slot"]
            and auth["status"] == c["auth_status"]
            and auth["revoked"] == (kind == "revoked"),
            label + "decision",
        )
        require(
            auth["extra"] == (kind == "extra" and arm == "C")
            and not auth["aliases"]
            and auth["identity"]
            == (4 if kind in ("missing", "empty", "spoof") and arm == "C" else 0),
            label + "untrusted input count",
        )
        require(
            lower <= auth["start"] <= auth["answer"] <= row["end"], label + "auth order"
        )
        lower = auth["answer"]
    identities = {}
    if app:
        require(
            app["source"] == 0
            and app["port"] == ports["app"]
            and app["host_ok"]
            and app["target_ok"]
            and app["method"] == c["method"]
            and app["body_ok"]
            and not app["chunked"],
            label + "application input",
        )
        require(
            not app["aliases"]
            and not app["cookie"]
            and not app["authorization"]
            and not app["approval"],
            label + "isolated fields",
        )
        identities = app["identities"]
        want = intended(c, mapping)
        if kind == "hop" and arm == "C" and "X-Authenticated-User" in identities:
            want["X-Authenticated-User"] = [c["slot"]]
        require(identities == want, label + "verified identity")
        require(
            lower <= app["start"] <= app["answer"] <= row["end"],
            label + "application order",
        )
    return {
        "status": expected,
        "auth": int(protected),
        "app": int(routed),
        "ids": identities,
        "input_extra": bool(auth and auth["extra"]),
        "input_client_ids": auth["identity"] if auth else 0,
        "alias_probe": row["alias_count"],
        "response_markers": row["markers"],
    }


def replay(plan, raw):
    profiles = plan["profiles"]
    require(
        set(profiles) == set(raw["runs"])
        and len({c["number"] for c in plan["cases"].values()}) == len(plan["cases"]),
        "profile and request IDs",
    )
    matrix = {}
    for profile, mapping in profiles.items():
        cases = {key: c for key, c in plan["cases"].items() if c["profile"] == profile}
        data = raw["runs"][profile]
        configs = data["configs"]
        require(
            len(configs) == (2 if profile == "session" else 1)
            and len(set(data["ports"].values())) == 6,
            "generation and port count",
        )
        for cfg in configs:
            require(
                cfg["mode"] == "0600"
                and not cfg["secret_hits"]
                and cfg["generated"] == cfg["regenerated"] == cfg["checked"],
                "immutable generated bytes",
            )
        for arm in "CX":
            run = data[arm]
            validate_server(arm, run, configs)
            require(set(run["clients"]) == set(cases), "client coverage")
            auth = join(cases, run, "auth")
            app = join(cases, run, "app")
            if profile == "session":
                validate_connections(run, auth)
            for k, c in cases.items():
                matrix.setdefault(k, {})[arm] = check_case(
                    k, c, arm, data, auth.get(k), app.get(k), mapping
                )
    require(set(matrix) == set(plan["cases"]), "complete coverage")
    diffs = [k for k, v in matrix.items() if v["C"] != v["X"]]
    require(
        all(plan["cases"][k]["allowed_difference"] for k in diffs),
        "unexpected difference",
    )
    totals = {}
    for arm in "CX":
        rows = [v[arm] for v in matrix.values()]
        totals[arm] = {
            "status": dict(Counter(str(r["status"]) for r in rows)),
            "auth": sum(r["auth"] for r in rows),
            "app": sum(r["app"] for r in rows),
            "post": sum(
                v[arm]["app"]
                for k, v in matrix.items()
                if plan["cases"][k]["method"] == "POST"
            ),
        }
    return {
        "planned": len(matrix),
        "different": diffs,
        "matched": len(matrix) - len(diffs),
        "cases": matrix,
        "totals": totals,
        "secret_hits": 0,
        "denied_dispatch": 0,
        "credential_dispatch": 0,
        "wrong_id": 0,
        "duplicate_post": 0,
    }
