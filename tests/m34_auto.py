"""Replay M33's isolated CA faults and read M34 transitions on the same processes."""

import argparse
import http.client
import json
import os
import re
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path

import m33_auto as prior
import m33_auto_audit as oracle
from m32_auto import save, sha
from m32_auto_audit import check, first
from m32_pebble import pebble

import tls

# Leave a little more time for validation plus durable publication in both
# pre-expiry lanes. The long outage uses the original first and second margins.
LIFETIMES = {"early": 30, "late": 25, "disk": 30}
CONTRACTS = {
    "HA1": "Initial five-name grace expiry and issuance yield ten events. No replay on new process.",
    "HA2": "One API failure, recovery before expiry, then explicit monitoring end during next renewal.",
    "HA3": "Two API failures, critical before expiry, handshake refused at expiry, independent SNI service, recovery on F2.",
    "HA4": "Post-validation storage failure keeps F1, no outage and one recovery on F2 after repair.",
    "HA5": "Retry start is not recovery. Compare publication, history and verified handshake separately.",
    "HA6": "Check assignment, sequence, generation, version, independent leaf eligibility and durations between paired transitions.",
}


def plan(exe):
    spec = prior.plan(exe)
    spec.update(
        schema="m34-auto-v1",
        history_contracts=CONTRACTS,
        cap_s=58,
        estimate_s={"setup": 3, "concurrent_lanes": 49, "cleanup": 3},
        lifetime_profile_s=LIFETIMES,
    )
    spec["sources"]["m34_auto.py"] = sha(Path(__file__))
    spec["observations"].extend(
        [
            "Before-expiry profiles add 5s of validity over M33 for the failed write and second CA challenge. Long outage unchanged.",
            "Capture cert events only after selected full TLS samples. Hold the challenge during the retry sample until after the page is read.",
            "A clean job, reload or retry start cannot add a clear. One warning and one automatic clear per failed renewal, critical when <= 1/12 lifetime or the retry crosses expiry.",
            "Expiry transition must occur within 1s of independently verified F1 notAfter. UTC and monotonic deltas within 50ms on this host. No clock adjustments.",
            "An unexpected operation, missing transition, late handshake, duplicated order or lost log invalidates the affected lane.",
        ]
    )
    return spec


class HistoryTrial(prior.Trial):
    def call(self, op, ready=True):
        raw = super().call(op, ready)
        if op == "metrics":
            self.identities = {
                int(index): int(identity)
                for index, identity in re.findall(
                    rb'(?m)^kubio_certificate_identity\{site="(\d+)",source="(?:acme|local)"\} (\d+)$',
                    raw,
                )
            }
        return raw

    def snapshot(self, label):
        first = super().snapshot(label)
        frame = self.output["events"][label]
        for row in frame["certificates"]:
            row["identity"] = self.identities[row["site"]]
        if label in {"issued", "start", "retrying", "recovered", "removed", "stopping"}:
            start = self.ms()
            command = [
                self.exe,
                "cert",
                "events",
                "-c",
                self.path,
                "--json",
                "--limit",
                "256",
            ]
            query = subprocess.run(command, check=False, capture_output=True, timeout=3)
            finish = self.ms()
            check(query.returncode == 0 and not query.stderr, "history command")
            page = json.loads(query.stdout)
            check(
                all(
                    re.fullmatch(r"issued[0-4]\.test|localhost", item["host"])
                    for item in page["events"]
                ),
                "test name",
            )
            self.output["history"][label] = {
                "begin_ms": start,
                "end_ms": finish,
                "utc_ms": time.time_ns() // 1_000_000,
                "page": page,
            }
        return first


def execute(lane, exe, output):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        ports = tls.ports(2)
        with pebble(
            root, *ports, lifetime=LIFETIMES[lane], challenge="tls-alpn-01"
        ) as ca:
            HistoryTrial(exe, root, ports, ca, output).trial(lane)


def pages(row):
    """Check complete snapshots, including stable prefixes for repeat reads."""
    by_instance = {}
    for label, snapshot in sorted(
        row["history"].items(), key=lambda pair: pair[1]["begin_ms"]
    ):
        frame = row["events"][label]
        page = snapshot["page"]
        run = page["run_id"]
        items = page["events"]
        check(
            frame["clients"][-1]["end_ms"]
            <= snapshot["begin_ms"]
            <= snapshot["end_ms"],
            "control timing",
        )
        check(
            re.fullmatch("[0-9a-f]{32}", run)
            and page["version"] == 1
            and page["capacity"] == 256
            and page["oldest"] == (1 if items else None)
            and page["latest"] == len(items) <= 256
            and page["overwritten"] == 0
            and page["gap"] == "initial"
            and page["missing"] is None
            and page["has_more"] is False
            and page["next_cursor"] == f"{run}:{len(items)}",
            "history envelope",
        )
        began = {}
        for seq, e in enumerate(items, 1):
            incident = (e["host"], e["identity"])
            start = began.get(incident)
            paired = (
                start is not None
                and e["previous"] in ("warning", "critical", "unavailable")
                and e["risk"] != "unmonitored"
            )
            check(
                e["previous_duration_ms"]
                == (e["elapsed_ms"] - start if paired else None),
                "paired duration",
            )
            began[incident] = e["elapsed_ms"]
            check(
                e["seq"] == seq
                and e["run_id"] == run
                and e["source"] == "acme"
                and e["host"] == f"issued{e['site']}.test"
                and e["at_ms"] <= snapshot["utc_ms"]
                and e["elapsed_ms"] >= 0,
                "history attribution",
            )
            if seq > 1:
                last = items[seq - 2]
                delta = e["elapsed_ms"] - last["elapsed_ms"]
                check(
                    delta >= 0 and abs(delta - (e["at_ms"] - last["at_ms"])) <= 50,
                    "event time",
                )
        old = by_instance.get(frame["instance"])
        if old is not None:
            check(
                old["run_id"] == run and old["events"] == items[: len(old["events"])],
                "prefix changed",
            )
        by_instance[frame["instance"]] = page
    check(
        len({p["run_id"] for p in by_instance.values()}) == row["stops"],
        "process lifetimes",
    )
    return {k: v["page"]["events"] for k, v in row["history"].items()}


def initial(rows, frames):
    check(len(rows) == 10, "initial transition count")
    for index, cert in enumerate(frames["issued"]["certificates"][:-1]):
        pair = [item for item in rows if item["site"] == index]
        check(
            len(pair) == 2
            and all(
                e["identity"] == cert["identity"] and e["generation"] == 4 for e in pair
            ),
            "grace assignment",
        )
        alarm, done = pair
        check(
            alarm["risk"] == "unavailable"
            and alarm["previous"] == "preparing"
            and alarm["trigger"] == "clock"
            and "issuance_overdue" in alarm["risk_reasons"]
            and alarm["available"] is False
            and alarm["version"] == 0
            and alarm["remaining_seconds"] is None,
            "grace history",
        )
        check(
            done["previous"] == "unavailable"
            and done["risk"] == "normal"
            and "issuance_overdue" in done["previous_reasons"]
            and done["trigger"] == "automatic_publish"
            and done["available"] is True
            and done["version"] == cert["version"] == 1
            and done["at_ms"] <= frames["issued"]["clients"][index]["handshake_utc_ms"],
            "grace recovery",
        )


def history(lane, row):
    frames = row["events"]
    p = pages(row)
    check(not p["start"], "unexpected startup history")
    if lane == "early":
        initial(p["issued"], frames)
    else:
        check(not p["issued"], "unexpected initial grace breach")

    items = p["recovered"]
    grades = [item["risk"] for item in items]
    before = frames["start"]["clients"][0]
    after = frames["recovered"]["clients"][0]
    expiry = before["not_after"]
    failed = first(frames["retry1"])
    held = frames["retrying"]
    check(
        p["retrying"]
        and "normal" not in [item["risk"] for item in p["retrying"]]
        and first(held)["retry_at"] is None
        and first(held)["state"] == "renewing",
        "premature clear",
    )
    if lane == "late":
        check(grades == ["warning", "critical", "unavailable", "normal"], "outage")
        urgent, lost = items[1:3]
        retry = first(frames["retry2"])["retry_at"]
        check(
            urgent["trigger"] == "job"
            and "retry_at_or_after_expiry" in urgent["risk_reasons"]
            and 0 < urgent["remaining_seconds"]
            and urgent["retry_margin_seconds"]
            == lost["retry_margin_seconds"]
            == expiry - retry
            < 0,
            "retry would cross expiry",
        )
        denied, other = frames["expired"]["clients"]
        check(
            lost["trigger"] == "clock"
            and "expired" in lost["risk_reasons"]
            and expiry * 1000 <= lost["at_ms"] <= expiry * 1000 + 1000
            and lost["at_ms"] <= denied["begin_utc_ms"]
            and denied["result"] == "rejected"
            and other["result"] == "verified"
            and other["status"] == 200
            and first(held)["risk"] == "unavailable"
            and p["retrying"] == items[:-1],
            "eligibility",
        )
    else:
        # A full UTC second below this threshold forces a clock transition.
        boundary = (expiry - (expiry - before["not_before"]) // 12) * 1000
        check(
            grades in (["warning", "normal"], ["warning", "critical", "normal"])
            and (items[-1]["at_ms"] < boundary or "critical" in grades),
            "pre-expiry progression",
        )
        if "critical" in grades:
            check(
                items[1]["trigger"] == "clock"
                and "imminent" in items[1]["risk_reasons"]
                and boundary <= items[1]["at_ms"] <= boundary + 1000,
                "pre-expiry clock",
            )

    identity = first(frames["start"])["identity"]
    warning, clear = items[0], items[-1]
    check(
        warning["trigger"] == "job"
        and warning["retry_margin_seconds"] == expiry - failed["retry_at"] > 0
        and warning["failure_stage"] == failed["failure_stage"]
        and 0 <= warning["at_ms"] // 1000 - failed["last_failure"] <= 1,
        "first renewal failure",
    )
    previous = "normal"
    for item in items:
        ok = item["risk"] == "normal"
        peer = after if ok else before
        at = item["at_ms"] // 1000
        check(
            item["identity"] == identity == first(frames["recovered"])["identity"]
            and item["site"] == 0
            and item["generation"] == (1 if lane == "disk" or item is warning else 3)
            and item["version"] == (2 if ok else 1)
            and item["not_after"] == peer["not_after"]
            and item["available"] == (peer["not_before"] <= at < peer["not_after"])
            and item["remaining_seconds"] == max(0, peer["not_after"] - at)
            and item["previous"] == previous
            and ("renewal_failed" in item["risk_reasons"]) == (not ok),
            "incident evidence",
        )
        previous = item["risk"]
    check(
        clear["trigger"] == "automatic_publish"
        and not clear["risk_reasons"]
        and "renewal_failed" in clear["previous_reasons"]
        and clear["retry_margin_seconds"] is None
        and clear["failure_stage"] is None
        and clear["available"]
        and row["history"]["retrying"]["utc_ms"]
        <= clear["at_ms"]
        <= after["handshake_utc_ms"]
        and before["fingerprint_sha256"] != after["fingerprint_sha256"],
        "recovery evidence",
    )
    if lane == "early":
        check(len(p["removed"]) == len(items) + 1, "monitoring end count")
        removed = p["removed"][-1]
        check(
            removed["trigger"] == "removed"
            and removed["risk"] == "unmonitored"
            and removed["available"] is None
            and removed["identity"] == identity
            and removed["generation"] == 3
            and removed["ended_in_generation"] == 4
            and removed["previous"] == "normal",
            "monitoring end",
        )
    if lane == "disk":
        check(
            p["stopping"] == items
            and failed["failure_stage"] == "storage"
            and frames["retry1"]["files"]["leaf"] == before["fingerprint_sha256"]
            and frames["retry1"]["counts"]["valid"] == 2,
            "storage failure",
        )

    # M33's lossless reference log is only an extra consistency check. It is
    # never used to manufacture history or to infer external service recovery.
    local = [
        r
        for r in row["log"]
        if r["instance"] == row["stops"] and r["event"] == "certificate_risk"
    ]
    check(
        len(local) == len(items)
        and all(
            all(
                e[k] == r[k]
                for k in (
                    "site",
                    "generation",
                    "previous",
                    "risk",
                    "version",
                    "risk_reasons",
                    "at_ms",
                    "retry_margin_seconds",
                )
            )
            for e, r in zip(items, local, strict=True)
        ),
        "divergent transition",
    )
    return {
        "grades": grades,
        "history_count": len(items),
        "monotonic_incident_ms": clear["elapsed_ms"] - warning["elapsed_ms"],
        "clear_minus_expiry_ms": clear["at_ms"] - 1000 * expiry,
        "verified_minus_clear_ms": after["handshake_utc_ms"] - clear["at_ms"],
        "clear_ms": clear["at_ms"],
        "verified_ms": after["handshake_utc_ms"],
        "observed_unavailability_ms": clear["elapsed_ms"] - items[-2]["elapsed_ms"]
        if lane == "late"
        else None,
    }


def audit(path):
    spec = json.loads(path.with_suffix(".plan.json").read_text())
    check(
        spec["history_contracts"] == CONTRACTS
        and spec["lifetime_profile_s"] == LIFETIMES,
        "history plan",
    )
    result = oracle.audit(path)
    data = json.loads(path.read_text())
    result["history"] = {lane: history(lane, data[lane]) for lane in LIFETIMES}
    result["passed"] += list(CONTRACTS)
    mutations = {
        "missing": lambda p: p["events"].pop(1),
        "duplicate": lambda p: p["events"].append(p["events"][0]),
        "sequence": lambda p: p["events"][0].update(seq=2),
        "wrong-host": lambda p: p["events"][1].update(host="issued1.test"),
        "mixed-run": lambda p: p["events"][2].update(run_id="0" * 32),
        "early-clear": lambda p: p["events"][-1].update(at_ms=p["events"][2]["at_ms"]),
        "unpaired-duration": lambda p: p["events"][0].update(previous_duration_ms=1),
        "wrong-cursor": lambda p: p.update(next_cursor=p["run_id"] + ":0"),
    }
    for name, edit in mutations.items():
        copy = deepcopy(data["late"])
        edit(copy["history"]["recovered"]["page"])
        try:
            history("late", copy)
        except ValueError:
            continue
        raise ValueError("undetected history mutation " + name)
    result["mutations"] += list(mutations)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("output", "kubio", "audit"):
        p.add_argument("--" + name, type=Path)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    os.environ.pop("SSLKEYLOGFILE", None)
    if args.audit:
        print(json.dumps(audit(args.audit)))
        return
    if not args.kubio or not args.output:
        p.error("--kubio and --output required")
    exe = args.kubio.resolve()
    spec = plan(exe)
    seal = args.output.with_suffix(".plan.json")
    if args.dry_run:
        save(seal, spec)
        print(json.dumps(spec))
        return
    check(not args.output.exists() and spec == json.loads(seal.read_text()), "plan")
    data = {
        lane: {"config": [], "events": {}, "history": {}, "stops": 0}
        for lane in LIFETIMES
    }
    with ThreadPoolExecutor(max_workers=3) as pool:
        tasks = {
            lane: pool.submit(execute, lane, exe, item) for lane, item in data.items()
        }
        for lane, task in tasks.items():
            try:
                task.result()
            except (
                ValueError,
                KeyError,
                TypeError,
                AssertionError,
                subprocess.SubprocessError,
                OSError,
                RuntimeError,
                StopIteration,
                http.client.HTTPException,
            ) as exc:
                # Controlled labels only. No traceback, credentials or CA output in receipts.
                data[lane]["error"] = (
                    str(exc)
                    if type(exc) is ValueError
                    and re.fullmatch(r"[a-zA-Z0-9 -]{1,64}", str(exc))
                    else type(exc).__name__
                )
    save(args.output, data)
    print(json.dumps(audit(args.output)))


if __name__ == "__main__":
    main()
