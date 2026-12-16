"""Reconstruct accepted POSTs from independent peer receipts and the sealed matrix."""

from collections import Counter
from copy import deepcopy

import cases
from cases import CASES, EXTRA, POOLS
from lab import ORDER, require


def evidence(profile, arm, data):
    require(
        data["exit"] == 0 and not data["log_secret_hits"] and not data["secret_hits"],
        "clean exit",
    )
    caddy = arm == "C"
    extra = profile == "rr3" and not caddy
    steps = CASES[profile] + (EXTRA if extra else [])
    if caddy:
        require(data["adapt"] == data["validate"] == 0, "reference input")
    else:
        require(data["artifacts"]["v1"]["input"] == data["input"], "same input")
        require(
            [a["key"] for a in data["activations"]]
            == (["v1", "v2", "v1-copy"] if extra else ["v1"]),
            "activations",
        )
        for action in data["activations"]:
            item = data["artifacts"][action["key"].split("-")[0]]
            require(
                item["checked"] and item["outputs"] == [action["sha256"]] * 2,
                "published config",
            )
    clients = data["clients"]
    require(
        [c["id"] for c in clients]
        == list(range(1, sum(s["samples"] for s in steps) + 1)),
        "client sequence",
    )

    def index(ledger):
        rows = data[ledger]
        result = {r["id"]: r for r in rows}
        require(len(rows) == len(result), "duplicate " + ledger)
        return result

    auth = index("auth")
    orders = index("orders")
    probes = data["probes"]
    require(bool(probes) == (profile != "bare"), "probe enablement")
    counts = Counter()
    for p in probes:
        counts[p["target"]] += 1
        require(
            p["number"] == counts[p["target"]]
            and p["target"] in POOLS[profile]
            and p["method"] == "GET"
            and p["host"]
            and p["probe"]
            and p["empty"]
            and not p["private"],
            "probe HTTP",
        )
    offset = 0
    report = {}
    old = 0
    main_port = clients[0]["port"]
    for j, (rule, phase) in enumerate(zip(steps, data["phases"], strict=True)):
        label = rule["label"]
        target = rule["eligible"]
        path = rule["path"]
        session = path in (ORDER, cases.MIRROR)
        threshold = profile == "threshold"
        health = (
            target
            if threshold
            else "".join(
                t
                for t in ("AB" if label == "switch-first" else POOLS[profile])
                if t not in rule["down"]
            )
        )
        watch = (
            ""
            if profile == "bare"
            else rule["watch"] or ("AB" if label == "switch-first" else POOLS[profile])
        )
        require(
            label == phase["label"]
            and phase["down"] == rule["down"]
            and phase["begin"] == offset
            and old <= phase["start"] <= phase["sample"],
            "transition " + label,
        )
        generation = 1 + max(0, j - len(CASES[profile]) + 1)
        if not caddy:
            require(
                phase["generation"] == generation
                and data["activations"][generation - 1]["us"] <= phase["start"]
                and not phase["upstream_waiting"]
                and not phase["upstream_in_use"],
                "generation and permits",
            )
            state = [
                o in health
                for o in ("AB" if label == "switch-first" else POOLS[profile])
            ]
            pools = phase["targets"].copy()
            require(state in pools, "not healthy " + label)
            pools.remove(state)
            require(all(all(pool) for pool in pools), "cross-pool state")
        batch = clients[offset : offset + rule["samples"]]
        old = batch[-1]["end"]
        for o in watch:
            done = [
                e
                for e in probes
                if e["target"] == o and phase["start"] < e["us"] <= old
            ]
            require(
                any(
                    e["status"] == (503 if o in rule["down"] else 200)
                    and e["us"] <= e.get("eof", old) <= phase["sample"]
                    for e in done
                ),
                "probe evidence " + label,
            )
            if threshold and j:
                require(len(done) == 1, "probe count")
                prev = clients[offset - 1]["end"]
                require(
                    not any(
                        p["target"] == o and prev <= p["us"] <= phase["start"]
                        for p in probes
                    ),
                    "extra result",
                )
        cycle = []
        status = []
        hold = rule["rule"] == "least"
        for k, c in enumerate(batch, 1):
            i = c["id"]
            blocked = k in rule["deny"]
            expected = (
                403
                if blocked and session
                else 401
                if blocked
                else 200
                if target
                else 503
            )
            require(
                c["status"] == expected
                and phase["sample"] <= c["start"] <= c["end"]
                and c["user"] == i % 2
                and ((hold and k == 1) == (c["port"] != main_port)),
                "client " + label,
            )
            status.append(expected)
            ts = c["start"]
            if session:
                a = auth.pop(i, None)
                require(
                    a
                    and ts <= a["us"] <= c["end"]
                    and a["user"] == c["user"]
                    and a["status"] == (403 if blocked else 204)
                    and all(
                        a[f] for f in ("uri", "forwarded", "empty", "host", "input")
                    ),
                    "gateway " + label,
                )
                ts = a["us"]
            if expected != 200:
                require(i not in orders, "unauthorized delivery")
                if expected == 503:
                    require(
                        c["body"] == ("" if caddy else "upstream unavailable"),
                        "503 body",
                    )
                continue
            b = orders.pop(i, None)
            require(
                b
                and ts <= b["us"] <= c["end"]
                and b["target"] == c["body"]
                and b["target"] in target
                and b["method"] == "POST"
                and all(b[f] for f in ("uri", "body", "host", "identity"))
                and not b["private"]
                and not b["probe"],
                "business " + label,
            )
            if hold and k == 1:
                require(
                    batch[-1]["end"] <= b["release"] <= phase["tail"], "open response"
                )
            cycle.append(b["target"])
        seq = "".join(cycle)
        if rule["rule"] == "first":
            require(seq == target[:1] * len(seq), "first")
        elif hold:
            require(set(seq[1:]) == set(target) - set(seq[0]), "least active")
        elif rule["rule"] == "uniform":
            require(
                len(seq) == cases.N
                and all(
                    abs(seq.count(t) / len(seq) - 1 / len(target)) <= cases.TOLERANCE
                    for t in target
                ),
                "uniform " + label,
            )
        elif seq:
            require(seq in target * (1 + len(seq) // len(target)), "cycle " + label)
        offset += len(batch)
        report[label] = {
            "count": dict(Counter(seq)),
            "status": dict(Counter(status)),
            "order": seq[:12],
        }
        if 503 in status:
            report[label]["body"] = batch[0]["body"]
    require(not auth and not orders, "orphan records")
    return report


def mutations(row):
    stage = next(p for p in row["phases"] if p["label"] == "exclude-B")
    idx = next(i for i, b in enumerate(row["orders"]) if b["id"] > stage["begin"])
    blocked = next(r["id"] for r in row["auth"] if r["status"] == 403)
    edits = {
        "wrong-target": lambda d: d["orders"][0].update(target="D"),
        "wrong-type": lambda d: d["orders"].append(d["probes"].pop(0)),
        "excluded-delivery": lambda d: d["orders"][idx].update(target="B"),
        "denied-delivery": lambda d: d["orders"].append(
            dict(d["orders"][0], id=blocked)
        ),
        "missing-post": lambda d: d["orders"].pop(),
        "duplicate-post": lambda d: d["orders"].append(d["orders"][0]),
        "wrong-identity": lambda d: d["orders"][0].update(identity=False),
        "wrong-path": lambda d: d["auth"][0].update(uri=False),
        "wrong-generation": lambda d: d["phases"][-1].update(generation=1),
        "wrong-recovery": lambda d: d["phases"].insert(5, d["phases"].pop(6)),
    }
    for name, edit in edits.items():
        d = deepcopy(row)
        edit(d)
        try:
            evidence("rr3", "K", d)
        except (ValueError, KeyError):
            continue
        raise ValueError("missed mutation " + name)
    return list(edits)
