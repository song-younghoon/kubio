"""Reconstruct the service contracts from independent TLS, socket and request receipts."""

import hashlib
import json
import math
from collections import Counter, defaultdict
from copy import deepcopy
from pathlib import Path

HERE = Path(__file__).resolve().parent
PILOT = {
    "profile": "Four reused H1 TLS sockets. 100 pilot reservations at 100/s. One separate H2 SSE on B from exclusion through rollback.",
    "choose_100": "Pilot p99 E<=10ms, dispatch p99<=5ms, combined fixture CPU <=75% of one CPU, auth and origin handler CPU each <=25%, no errors",
    "choose_50": "All pilot contracts valid, but above headroom not observed. Abort on failed response.",
    "latency_recovered": "First complete post-recovery 100 requests meet prior normal E p95 * 1.5 and E p99 <=10ms. Otherwise no claim.",
    "measurement": "Local synthetic hypothesis only. Scheduled arrivals. Four 100-request scored phases. Slot 0 and 99 in impact inject two business 503s on A.",
}
CONTRACT = {
    "Static": "Public 1024-byte HTML, MIME, ETag 304, range 206 and gzip roundtrip",
    "Files": "External symlink refused, SPA fallback excludes API miss",
    "Public": "Unauthenticated fixed public endpoint independent of private route",
    "Isolation": "Separate SNI and body on same URI, no business or auth traffic",
    "Session": "One empty auth GET per protected request, original URI and method",
    "Identity": "Two identities, group, sanitized forged client header and credentials",
    "Rewrite": "Original query on rewritten internal URI, expected Host, edited header",
    "Post": "Approved POST arrives exactly once with identical payload",
    "Refusal": "Denied POST and GET 403 with zero business delivery",
    "AuthFault": "Session service 503 never reaches business",
    "Passive": "Two 503s on A with both probes successful, B alone while excluded",
    "Expiry": "First expiry restores service on A with one remaining contribution",
    "Rotation": "Old TLS and fresh replacement leaf, second SNI unaffected",
    "Streaming": "H2 SSE on B delivers first and last events around rotation and rollback",
    "Reload": "Generation 2 on next retained and fresh TLS requests",
    "Invalid": "Invalid change rejected, both requests stay on generation 2",
    "Rollback": "Restored original configuration, generation 3",
    "Indeterminate": "Dropped POST after receipt is uncertain, no replay",
    "Drain": "Requests and permits returned, retired generations zero, all peers closed after stop",
}
STAGES = ("pilot", "normal", "impact", "standby", "recovered")
FIXED = {
    "refused_post": ["refused_post"],
    "offline": ["offline"],
    "other_before": ["second"],
    "check": [
        "static",
        "conditional",
        "range",
        "gzip",
        "boundary",
        "spa",
        "api404",
        "public",
        "get",
        "post",
        "deny",
    ],
    "standby_first": ["post"],
    "other_after": ["second"],
    "fresh": ["post"],
    "standby_last": ["post"],
    "first_back": ["post"],
    "recovered_post": ["post"],
    "update": ["post", "post"],
    "invalid": ["post", "post"],
    "rollback": ["post", "post"],
    "uncertain": ["uncertain"],
    "last": ["post"],
}


def need(value, label):
    if not value:
        raise ValueError(label)


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def quantile(values, q):
    return sorted(values)[math.ceil(len(values) * q / 100) - 1]


def expected_mix():
    # Independent of the scheduling implementation.
    chunk = "PSGUSGUDSUSGUSGSSGUS"
    names = {"P": "post", "U": "public", "S": "static", "G": "get", "D": "deny"}
    return [names[k] for k in chunk * 4 + chunk[1:] + chunk[:1]]


def select(d):
    rows = [r for r in d["requests"] if r["phase"] == "pilot"]
    window = d["windows"]["pilot"]
    elapsed_ns = (window["end"] - window["start"]) * 1000
    ids = {r["id"] for r in rows}
    handlers = {
        role: sum(r["cpu_ns"] for r in d[role] if r["id"] in ids)
        for role in ("auth", "orders")
    }
    headroom = (
        quantile([r["end"] - r["due"] for r in rows], 99) <= 10000
        and quantile([r["start"] - r["due"] for r in rows], 99) <= 5000
        and window["combined_cpu_ns"] <= elapsed_ns * 0.75
        and max(handlers.values()) <= elapsed_ns * 0.25
    )
    rate = 100 if headroom else 50
    if len(ids) != 100 or any(
        r["status"] != (403 if r["kind"] == "deny" else 200) for r in rows
    ):
        rate = 0
    return {
        "rate": rate,
        "elapsed_ns": elapsed_ns,
        "handlers_cpu_ns": handlers,
        "combined_cpu_ns": window["combined_cpu_ns"],
        "arrival_p99_us": quantile([r["start"] - r["due"] for r in rows], 99),
        "e_p99_us": quantile([r["end"] - r["due"] for r in rows], 99),
    }


def summary(rows):
    latency = [r["end"] - r["due"] for r in rows]
    denied = sum(r["status"] == 403 for r in rows)
    ok = sum(r["status"] == 200 for r in rows)
    injected = sum(r["status"] == 503 for r in rows)
    return {
        "scheduled": len(rows),
        "ok": ok,
        "denied": denied,
        "injected_503": injected,
        "errors": len(rows) - ok - denied,
        "missing": 0,
        "max_us": max(latency),
        **{f"p{k}_us": quantile(latency, k) for k in [50, 95, 99]},
        "samples_us": latency if len(rows) < 20 else None,
    }


def batches(d, groups):
    if not d["mixed"]:
        need(not d["windows"], "unexpected batch")
        return {}
    records = {}
    choice = d["selection"]
    need(
        choice == dict(select(d), committed_us=choice["committed_us"])
        and choice["rate"],
        "pilot choice",
    )
    end = 0
    need(set(d["windows"]) == set(STAGES), "phase count")
    for phase in STAGES:
        w = d["windows"][phase]
        rows = groups[phase]
        rate = 100 if phase == "pilot" else choice["rate"]
        need(
            w["start"] > end and w["rate"] == rate and w["combined_cpu_ns"] > 0,
            "arrival schedule",
        )
        need([r["kind"] for r in rows] == expected_mix(), "workload mix")
        end = w["end"]
        for j, r in enumerate(rows):
            need(
                r["slot"] == j
                and r["due"] == w["start"] + j * 1_000_000 // rate
                and r["end"] <= end
                and r["conn"] == f"lane{j % 4}",
                "slot",
            )
        records[phase] = {
            "start": w["start"],
            "end": end,
            "rate": rate,
            "totals": summary(rows),
            "paths": {
                path: summary([r for r in rows if r["kind"] == path])
                for path in sorted(set(expected_mix()))
            },
        }
    need(
        records["pilot"]["end"] <= choice["committed_us"] < records["normal"]["start"],
        "late selection",
    )
    need(
        records["pilot"]["end"]
        <= d["samples"]["warm"]["start"]
        < records["normal"]["start"],
        "warm",
    )
    return records


def joins(d, groups):
    def join(key):
        index = {r["id"]: r for r in d[key]}
        need(len(index) == len(d[key]), "duplicate " + key)
        return index

    auth, orders, client = join("auth"), join("orders"), join("requests")
    streams = join("client")
    ids = sorted([*streams, *client])
    need(len(streams) == 1 and ids == list(range(1, len(ids) + 1)), "missing or replay")
    (stream,) = streams.values()
    need(
        stream["status"] == 200
        and stream["sse"]
        and stream["body"]
        and stream["tail"]
        and not stream["private"]
        and stream["conn"] == "events",
        "live SSE",
    )
    index = b"<!doctype html><title>Orders</title>\n".ljust(1024, b" ")
    fixed = {
        "static": (200, index),
        "gzip": (200, index),
        "spa": (200, index),
        "range": (206, index[5:17]),
        "conditional": (304, b""),
        "boundary": (404, b""),
        "second": (200, b"other"),
        "api404": (404, b"unknown"),
        "public": (200, b"ok"),
    }
    failed = []
    for i in ids:
        sse = i in streams
        r = stream if sse else client[i]
        kind = "sse" if sse else r["kind"]
        phase = "stream" if sse else r["phase"]
        until = r["headers"] if sse else r["end"]
        verb = (
            "POST"
            if kind in ("post", "refused_post", "uncertain", "offline")
            else "GET"
        )
        rev = "v2" if phase in ("update", "invalid") else "v1"
        need(r["method"] == verb and r["start"] <= until, "method")
        if not sse:
            need(
                r["clean"]
                and r["due"] <= r["start"]
                and r["sent"] == (33 + len(str(i)) if verb == "POST" else 0),
                "client privacy or time",
            )
            sock = d["tls"][r["conn"]]
            need(sock["port"] == r["port"] and sock["us"] <= r["start"], "socket reuse")
            if kind in fixed:
                status, body = fixed[kind]
                need(
                    (r["status"], r["response"]) == (status, digest(body)),
                    "response " + kind,
                )
                need(r["compressed"] == (kind == "gzip"), "encoding")
                if kind in ("static", "gzip", "spa"):
                    need(r["html"], "MIME")
                if kind == "public":
                    need(r["revision"] == rev, "public header")
                continue
        a = auth.pop(i)
        need(
            a["valid"] and r["start"] <= a["us"] <= until and a["user"] == i % 2,
            "session identity, method or URI",
        )
        if kind in ("deny", "offline", "refused_post"):
            need(
                a["status"] == r["status"] == (503 if kind == "offline" else 403)
                and r["bytes"] == 0,
                "rejected",
            )
            continue
        receipt = orders.pop(i)
        need(
            a["status"] == 204
            and receipt["identity"]
            and receipt["clean"]
            and receipt["uri"]
            and receipt["revision"] == rev
            and receipt["user"] == i % 2
            and receipt["method"] == verb
            and receipt["body"]
            and receipt["bytes"] == r.get("sent", 0),
            "business identity, method, rewrite, revision or body",
        )
        need(a["us"] <= receipt["us"] <= receipt["headers"] <= until, "peer time")
        target = (
            "B"
            if phase in ("standby_first", "stream", "fresh", "standby", "standby_last")
            else "A"
        )
        need(receipt["target"] == target, "business scope")
        if kind == "uncertain":
            need(receipt["status"] is None and r["status"] == 502, "indeterminate POST")
        elif sse:
            need(
                receipt["status"] == 200
                and r["received"] < receipt["release"] <= r["ended"],
                "SSE flow",
            )
        else:
            fault = phase == "impact" and r["slot"] in (0, 99)
            if fault:
                failed.append((receipt["headers"], r["end"]))
            need(
                r["status"] == receipt["status"] == (503 if fault else 200)
                and r["response"] == digest(target.encode())
                and r["peer"] == target
                and r["revision"] == rev,
                "business response",
            )
    need(not auth and not orders, "unauthorized or orphan receipt")
    need(len(failed) == 2, "fault count")
    for phase, kinds in FIXED.items():
        need([r["kind"] for r in groups[phase]] == kinds, "request sequence " + phase)
    need(
        set(groups) == set(FIXED) | (set(STAGES) if d["mixed"] else {"impact"}),
        "unknown phase",
    )
    return failed, stream


def windows(d, failed):
    # M32-style independent intervals. From the receipt before writing headers
    # to completion at the client, shifted by the configured 5 s validity.
    events = [(lo + 5_000_000, hi + 5_000_000) for lo, hi in failed]
    s = d["samples"]
    for stage, live in (
        ("excluded", 2),
        ("held", 2),
        ("rotated", 2),
        ("still_down", 2),
        ("partial", 1),
        ("clear", 0),
    ):
        sample = s[stage]
        lo, hi = sample["start"], sample["end"]
        a, b = sample["policy"]["targets"]
        need(
            sample["policy"]["max_fails"] == 2
            and sample["policy"]["fail_duration_ms"] == 5000,
            "window config",
        )
        need(
            sum(u > hi for u, v in events) == live
            and sum(v < lo for u, v in events) == 2 - live,
            "ambiguous expiry boundary",
        )
        need(
            a["active_up"]
            and a["contributions"] == 2
            and a["failures"] == live
            and a["excluded"] == (live == 2)
            and sample["healthy"] == [live != 2, True]
            and b["active_up"]
            and b["contributions"] == 0
            and not b["excluded"],
            "exclusion",
        )
        if live == 2:
            need(
                events[0][0] - hi
                <= a["remaining_ms"] * 1000
                <= events[0][1] - lo + 1000,
                "deadline",
            )
    need(all(p["valid"] and p["status"] == 200 for p in d["probes"]), "probe inputs")
    need(
        {p["target"] for p in d["probes"] if failed[1][1] < p["us"] < events[0][0]}
        == {"A", "B"},
        "concurrent health",
    )
    return events


def publications(d, groups, stream):
    cfg = (HERE / "orders.toml.in").read_text()
    for key, value in d["ports"].items():
        cfg = cfg.replace(f"@{key}@", f"127.0.0.1:{value}")
    versions = [
        cfg,
        cfg,
        cfg.replace('"v1"', '"v2"'),
        cfg.replace("max_fails = 2", "max_fails = 0"),
        cfg,
        cfg,
    ]
    commands = ["check", "cert reload", "reload", "reload", "reload", "stop"]
    ops = d["operations"]
    need([op["command"] for op in ops] == commands, "unexpected command")
    cursor = 0
    for idx, (op, text) in enumerate(zip(ops, versions, strict=True)):
        need(
            op["config"] == digest(text.encode())
            and cursor <= op["start"] <= op["end"]
            and (op["code"] == 0) == (idx != 3),
            "control config or result",
        )
        cursor = op["end"]
    need(
        stream["received"] < ops[1]["start"] < ops[4]["end"] < stream["ended"],
        "SSE lifetime",
    )
    s = d["samples"]
    for label, sample in s.items():
        expected = (
            2
            if label in ("update", "invalid")
            else 3
            if label in ("rollback", "recovery", "quiet")
            else 1
        )
        need(
            sample["generation"] == expected and not sample["retired_aborted_total"],
            "generation",
        )
        leaf = "new" if sample["start"] >= ops[1]["end"] else "old"
        need(
            sample["certs"]
            == {
                d["leaves"][tag]["host"]: d["leaves"][tag]["fingerprint"]
                for tag in (leaf, "other")
            },
            "active leaves",
        )
    need(
        s["excluded"]["end"]
        < s["held"]["start"]
        < ops[1]["start"]
        <= ops[1]["end"]
        <= s["rotated"]["start"],
        "rotation ordering",
    )
    for i, phase in enumerate(("update", "invalid", "rollback"), 2):
        sample = s[phase]
        need(
            ops[i]["end"]
            <= sample["start"]
            <= sample["end"]
            <= groups[phase][0]["start"]
            and sample["retired_generations"] >= 1
            and sample["upstream_in_use"] >= 1
            and [r["conn"] for r in groups[phase]] == ["old", "fresh_" + phase],
            "stream or retained connection",
        )
    leaves = d["leaves"]
    need(len({r["fingerprint"] for r in leaves.values()}) == 3, "distinct leaves")
    tags = {
        "old",
        "other_before",
        "other_after",
        "fresh",
        "events",
        "uncertain",
        "offline",
        "refused_post",
        "fresh_update",
        "fresh_invalid",
        "fresh_rollback",
    }
    if d["mixed"]:
        tags.update(f"lane{i}" for i in range(4))
    need(set(d["tls"]) == tags, "TLS sockets")
    for tag, peer in d["tls"].items():
        source = (
            "other"
            if tag.startswith("other")
            else "new"
            if tag.startswith("fresh") or tag == "uncertain"
            else "old"
        )
        leaf = leaves[source]
        need(
            peer["host"] == leaf["host"]
            and peer["fingerprint"] == leaf["fingerprint"]
            and leaf["begin"] <= peer["utc"] < leaf["end"]
            and not peer["resumed"]
            and peer["alpn"] == ("h2" if tag == "events" else "http/1.1"),
            "TLS receipt",
        )
    need(
        d["tls"]["other_before"]["us"]
        < ops[1]["start"]
        < ops[1]["end"]
        < d["tls"]["other_after"]["us"],
        "second name",
    )
    need(
        stream["ended"] < groups["uncertain"][0]["start"] < groups["last"][0]["start"],
        "after rollback",
    )
    need(
        s["quiet"]["reload_success_total"] == 2
        and s["quiet"]["reload_failure_total"] == 1,
        "reload counts",
    )


def drained(d):
    s = d["samples"]
    quiet = s["quiet"]
    need(
        not d["secret_hits"]
        and not d["exit"]
        and d["cleanup"]["process_gone"]
        and d["cleanup"]["socket_gone"]
        and not any(d["cleanup"]["upstream"].values()),
        "stop",
    )
    need(
        not any(
            quiet[k]
            for k in (
                "connections",
                "retired_generations",
                "active_requests",
                "upstream_in_use",
                "upstream_waiting",
                "auth_jobs_active",
            )
        ),
        "permits",
    )
    sockets = Counter()
    for row in d["sockets"]:
        k = row["origin"]
        sockets[k] += row["delta"]
        need(sockets[k] >= 0, "peer shutdown order")
    need(
        set(sockets) == {"A", "B", "auth"} and not any(sockets.values()),
        "peer connections",
    )
    keys = (
        "fd",
        "pss_kib",
        "rss_kib",
        "upstream",
        "connections",
        "generation",
        "active_requests",
        "upstream_in_use",
        "upstream_waiting",
        "retired_generations",
    )
    return {
        label: {k: s[label][k] for k in keys}
        for label in (
            "start",
            "warm",
            "held",
            "rotated",
            "clear",
            "update",
            "rollback",
            "quiet",
        )
    }


def check(d):
    need("failure" not in d, "incomplete trial")
    rows = sorted(d["requests"], key=lambda r: r["id"])
    groups = defaultdict(list)
    for r in rows:
        groups[r["phase"]].append(r)
    failed, stream = joins(d, groups)
    metrics = batches(d, groups)
    events = windows(d, failed)
    publications(d, groups, stream)
    resources = drained(d)
    target = {r["id"]: r for r in d["orders"]}
    first_b = min(
        (r for r in rows if r["id"] in target and target[r["id"]]["target"] == "B"),
        key=lambda r: r["end"],
    )
    first_a = min(
        (
            r
            for r in rows
            if r["id"] in target
            and target[r["id"]]["target"] == "A"
            and r["start"] >= failed[1][1]
        ),
        key=lambda r: r["end"],
    )
    need(
        first_b["phase"] == "standby_first"
        and failed[1][1] < first_b["end"]
        and groups["standby_last"][0]["end"]
        < events[0][0]
        < events[0][1]
        < first_a["start"]
        and first_a["phase"] == "first_back"
        and first_a["end"] < events[1][0],
        "failover timeline",
    )
    tally = {
        "approved_posts": sum(
            r["method"] == "POST" and r["status"] == 200 for r in d["orders"]
        ),
        "orders": len(d["orders"]),
        "auth": len(d["auth"]),
        "probes": len(d["probes"]),
        "refused": sum(r["status"] == 403 for r in d["auth"]),
        "auth_unavailable": 1,
        "indeterminate_post": 1,
        "delivery_after_denial": 0,
        "duplicate_post": 0,
        "delivered_503": len(failed),
        "sse": 1,
    }
    latency = None
    if d["mixed"]:
        normal, after = (metrics[key]["totals"] for key in ("normal", "recovered"))
        if after["p95_us"] <= 1.5 * normal["p95_us"] and after["p99_us"] <= 10000:
            latency = metrics["recovered"]["end"]
        need(
            events[1][1] < metrics["recovered"]["start"] < stream["ended"]
            and stream["received"]
            < metrics["standby"]["start"]
            < metrics["standby"]["end"]
            < events[0][0],
            "phase separation",
        )
        need(
            sum(r["totals"]["errors"] for r in metrics.values()) == 2,
            "unplanned failures",
        )
    return {
        "contracts": len(CONTRACT),
        "counts": tally,
        "resources": resources,
        "timeline_us": {
            "first_503": failed[0][1],
            "second_503": failed[1][1],
            "excluded_observed": d["samples"]["excluded"]["end"],
            "first_b": first_b["end"],
            "sse_first": stream["received"],
            "sse_last": stream["ended"],
            "rotation": d["operations"][1]["end"],
            "new_tls": d["tls"]["fresh"]["us"],
            "expiry_bounds": events,
            "first_back_a": first_a["end"],
            "clear_observed": d["samples"]["clear"]["end"],
            "latency_recovered": latency,
            "rollback": d["operations"][4]["end"],
        },
        "selection": d.get("selection"),
        "phases": metrics,
    }


def audit(path):
    d = json.loads(path.read_text())
    plan = json.loads(path.with_suffix(".plan.json").read_text())
    need(
        plan["expected"] == CONTRACT
        and plan["pilot_rule"] == PILOT
        and plan["profile"] == expected_mix()
        and plan["mixed"] == d["mixed"]
        and plan["binary"] == d["binary"]
        and 0 < d["elapsed"] <= plan["cap_s"],
        "frozen plan",
    )
    for name, checksum in plan["sources"].items():
        need(digest((HERE.parents[1] / name).read_bytes()) == checksum, "source drift")
    if d["mixed"]:
        need(
            d["selection"] == json.loads(path.with_suffix(".choice.json").read_text()),
            "choice record",
        )
    result = check(d)
    changes = {
        "duplicate": lambda x: x["orders"].append(x["orders"][0]),
        "denied": lambda x: x["orders"][0].update(id=x["auth"][0]["id"]),
        "identity": lambda x: x["orders"][0].update(identity=False),
        "generation": lambda x: x["samples"]["invalid"].update(generation=3),
        "peer": lambda x: x["tls"]["fresh"].update(
            fingerprint=x["tls"]["old"]["fingerprint"]
        ),
        "sse": lambda x: x["client"][0].update(tail=False),
        "wrong_origin": lambda x: x["orders"][0].update(target="B"),
        "ignored_503": lambda x: next(
            r for r in x["requests"] if r["phase"] == "impact" and r["slot"] == 0
        ).update(status=200),
        "slot": lambda x: x["samples"]["quiet"].update(upstream_in_use=1),
        "missing_response": lambda x: x["requests"].pop(),
        "authorization": lambda x: x["auth"][0].update(valid=False),
        "private": lambda x: x["orders"][0].update(clean=False),
    }
    for name, mutate in changes.items():
        copy = deepcopy(d)
        mutate(copy)
        try:
            check(copy)
        except (KeyError, ValueError):
            continue
        raise ValueError("accepted mutation " + name)
    result["mutations"] = sorted(changes)
    return result
