"""Offline negative controls for a completed rehearsal. No credentials or binaries needed."""

import argparse
import json
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

from m21_rehearsal import MARKER, audit
from m21_timeline import render


def post_reentry(data, target):
    # The service may already be healthy on the other target. Count from the
    # first actual success at the restored origin, excluding earlier successes.
    events = {r["name"]: r["at_us"] for r in data["events"]}
    start = events[target + "-back"]
    plan = data["plan"]["checks"]
    rows = sorted(
        (
            r
            for r in data["clients"]
            if r["service"] == "S" and start <= r["start_us"] < events[target + "-normal"]
        ),
        key=lambda r: r["start_us"],
    )
    first = next(i for i, r in enumerate(rows) if r.get("origin") == target and r["status"] == 200)
    streak = rows[first : first + plan["streak"]]
    if len(streak) != plan["streak"] or any(r["status"] != 200 for r in streak):
        raise ValueError("incomplete post-reentry streak")
    elapsed = streak[-1]["end_us"] - start
    if elapsed > plan["streak_deadline_ms"] * 1000:
        raise ValueError("late post-reentry streak")
    new_pid = next(
        r["pid"]
        for r in data["sources"]
        if r["name"] == target and events[target + "-down"] < r["listen_us"] <= start
    )
    completion_ids = {r["id"] for r in data["origins"] if r["event"] == "complete" and r["pid"] == new_pid}
    if any(r["id"] not in completion_ids for r in streak if r["origin"] == target):
        raise ValueError("wrong source after recovery")
    return {
        "first_us": streak[0]["end_us"] - start,
        "streak_us": elapsed,
        "origins": dict(Counter(r["origin"] for r in streak)),
    }


def check(data):
    if audit(data) != data["summary"]:
        raise ValueError("baseline mismatch")
    svg = ElementTree.fromstring(render(data))
    if not svg.tag.endswith("}svg"):
        raise ValueError("missing timeline")
    labels = []

    def rejects(row, key, value, reason):
        saved = row[key]
        try:
            row[key] = value
            audit(data)
        except ValueError as err:
            if reason not in str(err):
                raise
            labels.append(reason)
        else:
            raise AssertionError(f"accepted {reason}")
        finally:
            row[key] = saved

    state = {r["label"]: r["status"] for r in data["samples"] if "label" in r}
    calls = [r for r in data["logs"] if r["event"] == "access"]
    pending = next(r for r in data["logs"] if r["event"] == "shutdown")
    forced = next(r for r in calls if r["outcome"] == "forced")
    rejects(calls[0], "request_id", calls[1]["request_id"], "duplicate access")
    rejects(calls[0], "generation", 9, "inconsistent generation")
    rejects(calls[0], "retries", 2, "retry or pool")
    rejects(data["origins"][0], "id", 0, "unmatched source events")
    rejects(data["certificates"], 1, data["certificates"][2], "certificate switch")
    rejects(state["quiescent"], "attempts_total", -1, "ledger attempts_total")
    rejects(state["quiescent"], "upstream_in_use", 1, "ledger upstream_in_use")
    rejects(state["S-unavailable"], "ready", 0, "control service impaired")
    rejects(state["S-unavailable"], "probes_total", 10**9, "unbounded probe")
    rejects(pending, "pending", 1, "shutdown outcomes")
    rejects(forced, "outcome", "response", "unexpected terminal state")
    rejects(calls[0], "failure", MARKER, "sensitive marker")
    return {"rejected": labels, "post_reentry": {k: post_reentry(data, k) for k in ("O1", "O2")}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    print(json.dumps(check(json.loads(args.source.read_text()))))
