"""Offline cross-checks of M22 stream evidence and negative controls, no servers."""

import argparse
import copy
import json
from pathlib import Path

import m22_streams as stream
from m22_streams import require, values


def ledgers(run):
    events = run["events"]
    (reload,) = [e for e in events if e["event"] == "reload"]
    (stop,) = [e for e in events if e["event"] == "shutdown"]
    require(
        reload["success"]
        and reload["generation"] == stop["generation"] == 2
        and stop["requests_total"] == stop["completed_total"] == 12
        and stop["tasks"]
        == stop["forced"]
        == stop["pending"]
        == stop["log_dropped_total"]
        == 0,
        "shutdown counters or failed reload",
    )
    access = [e for e in events if e["event"] == "access"]
    ids = [e["request_id"] for e in access]
    require(len(access) == len(set(ids)) == 12, "access log incomplete")
    clients = run["clients"]
    by_number = {e["request_id"]: e for e in access}
    for key, row in clients.items():
        kind, mode = key.split("-")
        (rid,) = values(row, "x-request-id")
        event = by_number.pop(int(rid))
        denied = mode == "deny"
        expected = "response"
        if kind == "ws" and not denied:
            expected = "upgrade"
        elif mode == "cancel":
            expected = "cancelled"
        require(
            event["generation"] == (2 if mode == "reload" else 1)
            and event["status"] == row.get("status", 200)
            and event["retries"] == 0
            and event["outcome"] == expected
            and event["target"] == (None if denied else 0),
            f"origin or generation mismatch {key}",
        )


def confirm(report):
    require(
        report["complete"] and stream.cases(report) == report["cases"], "case replay"
    )
    require(all(all(row.values()) for row in report["cases"].values()), "failed case")
    for arm, run in report["runs"].items():
        ports = run["ports"]
        file = stream.SITE / ("Caddyfile.in" if arm == "C" else "kubio.toml.in")
        for generation in ("v1", "v2"):
            require(
                run["configs"][generation] == stream.render(file, ports, generation),
                "template mismatch",
            )
        for req in run["origin"]:
            require(
                values(req, "x-forwarded-host") == [stream.HOST], "forwarded authority"
            )
        if arm != "C":
            ledgers(run)


def controls(report):
    def mutations(run):
        yield run["origin"], len(run["origin"]), run["origin"][0]
        yield (
            run["origin"][0]["headers"],
            len(run["origin"][0]["headers"]),
            ["authorization", "<redacted>"],
        )
        yield run["clients"]["grpc-live"], "rest", ["echo:v2:two"]
        yield run["clients"]["ws-live"], "first_ns", run["reload_trigger"]
        yield run["cancelled"], "sse", False
        yield run["clients"]["sse-deny"], "status", 200
        yield run["clients"]["grpc-reload"], "trailers", [["stream-result", "broken"]]
        yield run["events"][-1], "tasks", 1

    n = 0
    for i in range(len(list(mutations(report["runs"]["B"])))):
        damaged = copy.deepcopy(report)
        target, field, value = list(mutations(damaged["runs"]["B"]))[i]
        if isinstance(target, list):
            target.append(value)
        else:
            target[field] = value
        try:
            confirm(damaged)
        except ValueError:
            n += 1
        else:
            raise AssertionError(f"negative control {i} accepted")
    return n


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    result = json.loads(args.evidence.read_text())
    confirm(result)
    print(f"stream ledgers match, rejected {controls(result)} mutations")
