"""Reconstruct passive windows from independent HTTP receipts, not Kubio counters."""

from collections import Counter
from copy import deepcopy

import scenarios as spec


def check(ok, text):
    if not ok:
        raise ValueError(text)


MARGIN = spec.MARGIN_MS * 1000


def matching(policy, auth, order, client, uncertain):
    status = str(order["status"])
    matches = sum(
        s == status or s == status[0] + "xx" for s in policy["unhealthy_status"]
    )
    if policy["unhealthy_latency_ms"]:
        # Upstream RoundTrip lies between peer service time and the enclosing
        # auth-reply → client-header interval. Body consumption is out of scope.
        threshold = policy["unhealthy_latency_ms"] * 1000
        lower = order["headers"] - order["us"]
        upper = client["headers"] - auth["headers"]
        if lower >= threshold + MARGIN:
            matches += 1
        elif upper >= threshold - MARGIN:
            uncertain.add(client["case"])
    return matches


class History:
    """Keep the entire receipt history for this finite experiment, including duplicates."""

    def __init__(self, policy):
        self.policy = policy
        self.duration = (policy["fail_duration_ms"] or 0) * 1000
        self.limit = policy["max_fails"] or 1
        self.events = {"A": [], "B": []}
        self.uncertain = set()

    def live(self, origin, low, high, label):
        retained = []
        for before, after in self.events[origin]:
            if before + self.duration >= high + MARGIN:
                retained.append((before, after))
            elif after + self.duration > low - MARGIN:
                self.uncertain.add(label)
                if after + self.duration > low:
                    retained.append((before, after))
        return retained

    def observe(self, auth, order, client, down, arm):
        label = client["case"]
        latest = order["us"] if order else client["headers"]
        times = {o: self.live(o, auth["headers"], latest, label) for o in "AB"}
        available = [o for o in "AB" if len(times[o]) < self.limit and o not in down]
        if auth["status"] != 204:
            check(not order, "denial bypass")
        elif label not in self.uncertain:
            if self.policy["balance"] == "first":
                available = available[:1]
            check(
                (not order and not available)
                or (order and order["target"] in available),
                "selection " + label,
            )
        added = 0
        if order:
            added = matching(self.policy, auth, order, client, self.uncertain)
            self.events[order["target"]].extend(
                [(order["headers"], client["headers"])] * added
            )
        snap = client.get("snapshot")
        if arm == "K":
            check(
                snap["us"] >= client["end"]
                and client["generation"] == snap["generation"],
                "status generation",
            )
            check(
                snap["policy"]
                == (
                    {"fail_duration_ms": self.duration // 1000, "max_fails": self.limit}
                    if self.duration
                    else None
                ),
                "effective policy",
            )
        else:
            check(snap is None, "unobserved counters")
        finish = snap["us"] if snap else client["end"]
        counts = []
        for idx, origin in enumerate("AB"):
            retained = self.live(origin, client["headers"], finish, label)
            count = min(len(retained), self.limit)
            counts.append(count)
            if not snap or label in self.uncertain:
                continue
            blocked = count == self.limit
            check(
                snap["up"][idx] == (origin not in down and not blocked),
                "combined availability " + label,
            )
            if not self.duration:
                check(snap["targets"] is None, "window omitted")
                continue
            target = snap["targets"][idx]
            check(
                target["active_up"] == (origin not in down)
                and target["excluded"] == blocked,
                "status conditions " + label,
            )
            check(
                target["failures"] == count
                and target["contributions"] == len(self.events[origin]),
                "count " + label,
            )
            remaining = 1000 * target["remaining_ms"]
            if blocked:
                oldest, newest = retained[-self.limit]
                check(
                    oldest + self.duration - finish - 2000
                    <= remaining
                    <= newest + self.duration - client["end"] + 2000,
                    "remaining time",
                )
            else:
                check(remaining == 0, "not excluded")
        return counts, added


def barrier(data, phase, down, offset):
    check(phase["begin"] == offset and phase["down"] == down, "phase control")
    for o in "AB":
        check(
            any(
                p["target"] == o
                and p["status"] == (503 if o in down else 200)
                and phase["start"] < p["us"] <= p.get("eof", -1) <= phase["sample"]
                for p in data["probes"]
            ),
            "probe boundary " + o,
        )
    return phase["sample"]


def validate(name, arm, data):
    check(
        data["exit"] == data["log_secret_hits"] == data["secret_hits"] == 0,
        "privacy/exit",
    )
    caddy = arm == "C"
    profile = spec.CASES[name]
    generations = [(profile, profile["groups"])]
    if caddy:
        check(data["validate"] == data["adapt"] == 0, "reference")
    else:
        workflow = name == "off"
        if workflow:
            generations.extend(
                [(spec.CASES["orders"], spec.APPLY), (spec.CASES["off"], spec.ROLLBACK)]
            )
        check(
            [a["key"] for a in data["activations"]]
            == (["v1", "v2", "v1"] if workflow else ["v1"]),
            "configuration changes",
        )
        check(data["input"] == data["artifacts"]["v1"]["source"], "same source")
        for action in data["activations"]:
            check(
                data["artifacts"][action["key"]]["outputs"] == [action["hash"]] * 2,
                "activation hash",
            )
    probes = Counter()
    check(bool(data["probes"]) == bool(profile["interval_ms"]), "active setting")
    for p in data["probes"]:
        target = p["target"]
        probes[target] += 1
        check(
            target in ("A", "B")
            and p["number"] == probes[target]
            and p["method"] == "GET"
            and p["host"]
            and p["empty"]
            and not p["private"]
            and not p["probe"],
            "isolated health traffic",
        )
        check(
            p["status"] == 200
            or (name == "combined" and target == "A" and p["status"] == 503),
            "health result",
        )
    clients = data["clients"]
    receipts = {v["id"]: v for v in data["orders"]}
    check(len(receipts) == len(data["orders"]), "duplicate POST")
    check(
        len(clients) == len(data["auth"]) and len({c["port"] for c in clients}) == 1,
        "one auth per request, same TLS socket",
    )
    check(len(data["clock"]) == len(generations), "epochs")
    uncertain = set()
    report = {}
    prev = idx = phase = 0
    for generation, (policy, groups) in enumerate(generations, 1):
        begin = data["clock"][generation - 1]
        if not caddy:
            check(
                prev <= data["activations"][generation - 1]["time"] <= begin,
                "generation order",
            )
        state = History(policy)
        down = ""
        if policy["interval_ms"]:
            prev = barrier(data, data["phases"][phase], down, idx)
            check(prev <= begin, "ready")
            phase += 1
        for label, steps in groups.items():
            summary = report[label] = []
            for rule in steps:
                if rule["probes_down"] is not None:
                    down = rule["probes_down"]
                    prev = barrier(data, data["phases"][phase], down, idx)
                    phase += 1
                auth = data["auth"][idx]
                item = clients[idx]
                idx += 1
                check(
                    auth["id"] == item["id"] == idx
                    and item["case"] == label
                    and item["generation"] == generation,
                    "serial control",
                )
                check(
                    item["user"] == auth["user"] == idx % 2
                    and auth["status"] == (403 if rule["deny"] else 204)
                    and all(
                        auth[k] for k in ("uri", "host", "input", "empty", "forwarded")
                    ),
                    "session",
                )
                check(
                    max(begin, prev, item["scheduled"])
                    <= item["start"]
                    <= auth["us"]
                    <= auth["headers"]
                    <= item["headers"]
                    <= item["end"],
                    "clock order",
                )
                if rule["at_ms"] is not None:
                    check(
                        item["scheduled"] == begin + rule["at_ms"] * 1000,
                        "scheduled time",
                    )
                if item["start"] - item["scheduled"] > spec.JITTER_MS * 1000:
                    state.uncertain.add(label)
                if rule["delay"] == "auth":
                    check(
                        auth["headers"] - auth["us"] >= spec.DELAY_MS * 1000,
                        "slow session",
                    )
                prev = item["end"] if caddy else item["snapshot"]["us"]
                order = receipts.pop(idx, None)
                if order:
                    check(
                        auth["headers"]
                        <= order["us"]
                        <= order["headers"]
                        <= item["headers"],
                        "origin clock",
                    )
                    check(
                        order["method"] == "POST"
                        and not (order["private"] or order["probe"])
                        and all(order[k] for k in ("host", "identity", "body", "uri")),
                        "order HTTP",
                    )
                    check(
                        order["status"] == item["status"]
                        and order["target"] == item["body"],
                        "return path",
                    )
                    if rule["delay"] == "header":
                        check(
                            order["headers"] - order["us"] >= spec.DELAY_MS * 1000,
                            "slow headers",
                        )
                    if rule["delay"] == "body":
                        check(
                            order["headers"] + spec.DELAY_MS * 1000
                            <= order["body_sent"]
                            <= item["end"],
                            "slow body",
                        )
                counts, added = state.observe(auth, order, item, down, arm)
                dest = order["target"] if order else "-"
                expected = rule["target"]
                if expected == "either":
                    expected = "AB"
                elif expected == "other":
                    expected = "AB".replace(data["orders"][0]["target"], "")
                if label not in state.uncertain:
                    check(
                        dest in expected and item["status"] == rule["code"],
                        "expected receipt " + label,
                    )
                    if dest == "-" and not rule["deny"]:
                        check(
                            item["body"] == ("" if caddy else "upstream unavailable"),
                            "all-down body",
                        )
                summary.append(
                    {
                        "id": idx,
                        "target": dest,
                        "status": item["status"],
                        "start_ms": (item["start"] - begin) / 1000,
                        "client_headers_ms": (item["headers"] - begin) / 1000,
                        "counts": counts,
                        "added": added,
                    }
                )
        uncertain.update(state.uncertain)
    check(
        idx == len(clients) and not receipts and phase == len(data["phases"]),
        "coverage",
    )
    if name in ("off", "orders", "refail"):
        check(
            any(
                p["target"] == "A"
                and clients[2]["headers"]
                <= p["us"]
                <= p.get("eof", -1)
                < clients[3]["start"]
                for p in data["probes"]
            ),
            "intervening active success",
        )
    return report, uncertain


def mutations(rows):
    cases = [
        ("failure-clock", "orders", "orders", 0, "headers", -1),
        ("cleared-on-success", "orders", "clients", 1, "failures", 0),
        (
            "overlap-deduplicated",
            "overlap-threshold-2",
            "clients",
            0,
            "contributions",
            1,
        ),
        ("early-return", "orders", "clients", 3, "excluded", False),
        ("wrong-origin", "orders", "orders", 3, "target", "A"),
        ("after-denial", "all", "orders", 0, "id", 4),
        ("duplicate-post", "orders", "orders", 0, "id", 2),
        ("probe-leak", "orders", "probes", 0, "private", True),
        ("wrong-generation", "off", "clients", -1, "generation", 2),
    ]
    caught = []
    for tag, name, table, index, key, value in cases:
        if name not in rows:
            continue
        data = deepcopy(rows[name]["K"])
        item = data[table][index]
        if tag == "after-denial":
            # Add a plausible extra POST without disturbing prior valid deliveries.
            item = deepcopy(item)
            rejected = data["clients"][value - 1]
            item.update(
                status=403,
                us=data["auth"][value - 1]["headers"],
                headers=rejected["headers"],
            )
            rejected["body"] = item["target"]
            data["orders"].append(item)
        if key in ("failures", "contributions", "excluded"):
            item = item["snapshot"]["targets"][0]
        check(item[key] != value, "mutation changes a value")
        item[key] = value
        try:
            validate(name, "K", data)
        except ValueError as error:
            if tag == "after-denial":
                check(str(error) == "denial bypass", "expected denial check")
            caught.append(tag)
            continue
        raise ValueError("mutation missed " + tag)
    return caught


def audit(rows, sealed):
    check(set(rows) == set(sealed["cases"]), "profiles")
    result = {
        "differential": len(sealed["case_numbers"]),
        "extra": len(spec.APPLY) + len(spec.ROLLBACK),
        "mutations": mutations(rows),
        "arms": {},
        "cases": {},
    }
    uncertain = set()
    for arm in ("C", "K"):
        totals = Counter()
        report = {}
        for name, pair in rows.items():
            check(pair["C"]["input"] == pair["K"]["input"], "input parity")
            data = pair[arm]
            details, issues = validate(name, arm, data)
            uncertain.update(issues)
            report[name] = details
            totals.update(
                {k: len(data[k]) for k in ("clients", "auth", "orders", "probes")}
            )
            totals["denied"] += sum(a["status"] == 403 for a in data["auth"])
        result["arms"][arm] = {
            "counts": dict(totals),
            "counter_source": "model prediction"
            if arm == "C"
            else "snapshot checked against model",
            "profiles": report,
        }
    grades = Counter(
        {
            "matched": 0,
            "policy": 0,
            "expected_difference": 0,
            "uncertain": 0,
            "failed": 0,
            "not_run": 0,
        }
    )
    for key, label in sealed["case_numbers"].items():
        if label in uncertain:
            grade = "uncertain"
        elif label == "local-503":
            grade = "expected_difference"
        elif label.endswith("-survivor"):
            grade = "policy"
        else:
            grade = "matched"
        result["cases"][key] = {"label": label, "grade": grade}
        grades[grade] += 1
    result["grades"] = dict(grades)
    result["uncertain"] = sorted(uncertain)
    return result
