"""Independent HTTPS evidence join. Never consumes converter ranks or settings."""

from copy import deepcopy
from itertools import pairwise

from m27_reference import require
from m28_receipts import join, validate_server


def check(arm, k, c, data, auth, app):
    run = data[arm]
    label = arm + " " + k + " "
    record = run["clients"][k]
    code = 200 if c["kind"] == "other" and arm == "C" else c["status"]
    require(
        record["number"] == c["number"]
        and record["status"] == code
        and record["branch"] == c["branch"],
        label + "response & branch",
    )
    require(
        record["alpn"] == ("h2" if c["channel"] == "h2" else "http/1.1")
        and record["alias_count"] == (8 if c["kind"] == "aliases" else 0),
        label + "transport",
    )
    require(
        not record["secret_hits"]
        and not record["exposure"]
        and record["challenge_ok"]
        and record["location_ok"],
        label + "response fields",
    )
    body = "empty"
    if c["branch"] == "fallback":
        body = "fallback"
    elif c["branch"] == "health":
        body = "healthy"
    elif c["policy"] == "session" and code != 200:
        body = "denied"
    elif c["method"] != "HEAD" and c["app"]:
        body = "ok"
    require(record["body"] == body, label + "body")
    require(
        (auth is not None) == (c["policy"] == "session")
        and (app is not None) == bool(c["app"]),
        label + "receipt count",
    )
    begin = record["start"]
    end = record["end"]
    require(run["activations"]["1"]["end"] <= begin < end, label + "timestamps")
    if auth:
        require(
            auth["port"] == data["ports"]["auth"]
            and auth["host_ok"]
            and auth["method"] == "GET"
            and auth["size"] == 0
            and not auth["chunked"]
            and auth["single"]
            and auth["forwarded"] == c["forwarded"]
            and auth["verb"] == c["method"]
            and auth["uri"] == c["target"]
            and auth["slot"] == (0 if c["basic"] else c["slot"])
            and not auth["identity"]
            and not auth["aliases"],
            label + "decision input",
        )
        require(
            auth["status"] == (204 if code == 200 else code)
            and begin <= auth["start"] <= auth["answer"] <= end,
            label + "decision output",
        )
        begin = auth["answer"]
    if app:
        want = {}
        if c["policy"] != "public":
            want["X-Authenticated-User"] = [c["slot"]]
        if c["policy"] == "session":
            want["X-Authenticated-Groups"] = [c["slot"]]
        require(
            app["port"] == data["ports"]["app" + str(c["app"])]
            and app["app"] == c["app"]
            and app["host_ok"]
            and app["method"] == c["method"]
            and app["uri"] == c["final"]
            and app["size"]
            == (len(b"binary\x00order\xff") if c["method"] == "POST" else 0)
            and not app["chunked"]
            and app["body_ok"]
            and begin <= app["start"] <= app["answer"] <= end,
            label + "application",
        )
        require(
            not app["aliases"] and not app["credentials"] and app["identities"] == want,
            label + "identity",
        )
    return {
        "status": code,
        "branch": record["branch"],
        "auth": auth and auth["uri"],
        "forwarded": auth and auth["forwarded"],
        "app": app and app["app"],
        "uri": app and app["uri"],
    }


def replay(plan, ledger):
    cases = plan["cases"]
    runs = ledger["runs"]
    require(
        set(runs) == {c["profile"] for c in cases.values()}
        and sorted(c["number"] for c in cases.values())
        == list(range(1, len(cases) + 1)),
        "coverage",
    )
    matrix = {}
    for profile, data in runs.items():
        (cfg,) = data["configs"]
        require(
            data["stage"] == "complete"
            and cfg["mode"] == "0600"
            and cfg["validated"]
            and not cfg["secret_hits"]
            and cfg["generated"] == cfg["regenerated"] == cfg["checked"]
            and len(set(data["ports"].values())) == 5,
            profile + " configuration",
        )
        if profile == "previous":
            require(cfg["input"] == plan["previous"], "unchanged old fixture")
        for arm in "CX":
            run = data[arm]
            validate_server(arm, run, [cfg])
            wanted = {
                key: c
                for key, c in cases.items()
                if c["profile"] == profile and (not c["only_x"] or arm == "X")
            }
            clients = run["clients"]
            require(set(clients) == set(wanted), arm + " clients")
            auth = join(wanted, run, "auth")
            app = join(wanted, run, "app")
            for key, c in wanted.items():
                matrix.setdefault(key, {})[arm] = check(
                    arm, key, c, data, auth.get(key), app.get(key)
                )
            h1 = [key for key, c in wanted.items() if c["channel"] == "h1"]
            if h1:
                require(
                    len({clients[k]["port"] for k in h1}) == 1
                    and all(
                        clients[i]["end"] <= clients[j]["start"]
                        for i, j in pairwise(h1)
                    ),
                    arm + " one H1",
                )
            h2 = [key for key, c in wanted.items() if c["channel"] == "h2"]
            if h2:
                require(
                    len({clients[k]["port"] for k in h2}) == 1
                    and [clients[k]["stream"] for k in h2] == [1, 3, 5]
                    and max(auth[k]["start"] for k in h2)
                    < min(auth[k]["answer"] for k in h2)
                    and all(
                        clients[i]["end"] <= auth[j]["answer"]
                        for i, j in pairwise(reversed(h2))
                    ),
                    arm + " ordered H2",
                )
    shared = [k for k, c in cases.items() if not c["only_x"]]
    diffs = [k for k in shared if matrix[k]["C"] != matrix[k]["X"]]
    require(diffs == ["other-host"] and len(shared) >= 40, "unplanned difference")
    return {
        "profiles": len(runs),
        "shared": len(shared),
        "matched": len(shared) - len(diffs),
        "differences": diffs,
        "kubio_only": len(cases) - len(shared),
        "failed": 0,
        "unauthorized": 0,
        "wrong_origin": 0,
        "wrong_user": 0,
        "credential_leak": 0,
        "duplicate_post": 0,
        "secret_hits": 0,
        "receipts": {
            arm: {
                "auth": sum(len(p[arm]["auth"]) for p in runs.values()),
                "app": sum(len(p[arm]["app"]) for p in runs.values()),
                "post": sum(
                    row["method"] == "POST"
                    for p in runs.values()
                    for row in p[arm]["app"]
                ),
            }
            for arm in "CX"
        },
    }


def mutation_checks(plan, ledger):
    checks = {
        "branch": lambda x: x["clients"]["vertical"].update(branch="public"),
        "auth_uri": lambda x: x["auth"][0].update(uri="/wrong"),
        "forwarded": lambda x: x["auth"][0].update(forwarded="/wrong"),
        "final_uri": lambda x: x["app"][0].update(uri="/wrong"),
        "origin": lambda x: x["app"][0].update(app=2),
        "denied_dispatch": lambda x: x["app"].append(
            x["app"][0]
            | {"case": "deny-403", "number": plan["cases"]["deny-403"]["number"]}
        ),
        "missing": lambda x: x["auth"].pop(),
        "duplicate": lambda x: x["app"].append(x["app"][0]),
        "generation": lambda x: x["idle"].update(generation=2),
    }
    for name, mutate in checks.items():
        changed = deepcopy(ledger)
        mutate(changed["runs"]["orders"]["X"])
        try:
            replay(plan, changed)
        except ValueError:
            continue
        raise AssertionError("mutation accepted " + name)
    return list(checks)
