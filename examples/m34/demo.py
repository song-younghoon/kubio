"""Find a resolved certificate incident without reading stderr, then exhaust the ring."""

import argparse
import contextlib
import copy
import fcntl
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
OLD = BASE.parent / "m33"
sys.path.insert(0, str(OLD))
spec = importlib.util.spec_from_file_location("manual_fixture", OLD / "demo.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
sys.path.pop(0)
check, HOST, sha, utc = fixture.check, fixture.HOST, fixture.sha, fixture.utc_ms
CAPACITY = 256
BUDGET = 46
# generation, site, fixture leaf, version, previous, next, trigger
# The two effects in 'pair' share the publication instant. They need no host ordering.
EXPECTED = {
    "deadline1": [(1, 0, "A1", 1, "normal", "warning", "clock")],
    "deadline2": [(1, 0, "A1", 1, "warning", "critical", "clock")],
    "restore": [(1, 0, "A2", 2, "critical", "normal", "manual_reload")],
    "reject": [(2, 1, "B", 1, "normal", "warning", "manual_reload")],
    "pair": [
        (2, 1, "B", 1, "warning", "normal", "manual_reload"),
        (2, 0, "A3", 2, "normal", "critical", "manual_reload"),
    ],
    "long": [(2, 0, "A2", 3, "critical", "normal", "manual_reload")],
    "tighten": [(3, 0, "A2", 1, "normal", "warning", "policy_change")],
    "move": [(5, 0, "C", 1, None, "critical", "install")],
    "disable": [(5, 0, "C", 1, "critical", "unmonitored", "tls_off")],
    "delete": [(6, 2, "A2", 1, "warning", "unmonitored", "removed")],
    "add": [(8, 0, "A2", 1, None, "warning", "install")],
    "relax": [(9, 0, "A2", 1, "warning", "normal", "policy_change")],
}
CONTRACTS = {
    "H01": "Two healthy SNI, initial empty cursor, no status/history during pressure.",
    "H02": "Expiry thresholds reached without reads, followed by manual clear.",
    "H03": "Current normal, dropped log count increases while history remains complete.",
    "H04": "Fresh TLS peers on both names before, during and after critical.",
    "H05": "Invalid batch keeps both old leaves; failure and repair recorded on B.",
    "H06": "One publication, two events in same millisecond. Same leaf is a no-op.",
    "H07": "Policy-only clear on unchanged leaf, identical and rejected reloads silent.",
    "H08": "Reorder preserves identity, slot reuse and re-addition separate lifetimes.",
    "H09": "TLS off and deletion are observation ends, neither counts as recovery.",
    "H10": "Name query after removal uses historical assignments.",
    "H11": "Small filtered pages, no-match advancement, idempotent retry.",
    "H12": "255, 256, 257, 515 exact retention and continued delivery.",
    "H13": "Old cursor and stale page detect global loss even with a host filter.",
    "H14": "A different name alone can displace all records for the previous name.",
    "H15": "Concurrent reads, slow and disconnected readers, publication and reload.",
    "H16": "Idle resources, socket and process cleanup with pending clients.",
    "H17": "Restart marks unknown gap, explicit fresh baseline and continued reads.",
}
VERIFIED = {
    "before": "A1",
    "other_before": "B",
    "during": "A1",
    "other_during": "B",
    "after": "A2",
    "other_after": "B",
    "kept": "A2",
    "other_kept": "B",
    "pair": "A3",
    "long": "A2",
    "policy": "A2",
    "readded": "A2",
    "relax": "A2",
    "busy": "A2",
    "full": "B",
    "restart": "A2",
}
STAGES = [
    # label, site order, warning seconds, critical seconds
    ("base", "AB", 6, 3),
    ("prepare", "AB", 180, 120),
    ("tighten", "AB", 1300, 120),
    ("repeat", "AB", 1300, 120),
    ("move", "CBA", 1300, 120),
    ("invalid", "CBA", 10, 10),
    ("disable", "cBA", 1300, 120),
    ("delete", "B", 1300, 120),
    ("add", "AB", 1300, 120),
    ("relax", "AB", 180, 120),
]


def plan(binary):
    files = [
        BASE / "demo.py",
        OLD / "manual.toml.in",
        OLD / "demo.py",
        OLD / "manual_audit.py",
    ]
    return {
        "schema": "kubio.m34.manual.v1",
        "kubio_sha256": binary,
        "sources": {
            str(path.relative_to(BASE.parents[1])): sha(path.read_bytes())
            for path in files
        },
        "contracts": CONTRACTS,
        "transitions": EXPECTED,
        "config": STAGES,
        "fresh_tls": VERIFIED,
        "cap_s": BUDGET,
        "estimated_s": {
            "prepare": 1,
            "silent": 8,
            "reloads": 2,
            "wrap": 10,
            "cleanup": 2,
        },
        "capacity": CAPACITY,
        "expect": "During blocked stderr stop queries until manual restore. Warning and critical no later than 1500ms after leaf expiry minus 6s and 3s. Other events inside command UTC ms windows. No backward wall steps in this fixture. Clock and TLS receipt times use the same host.",
        "limits": "No public CA. Fail on unexpected replies, sequence, cursor, name, TLS peer, missing log pressure or handler leak. 502 alternating B short/long swaps, latest 515. At most 4 slow + 3 parallel readers, all sockets timed. Final FD and tasks within 2 of idle, retired and active zero, PSS growth <64 MiB. Stop within 4s.",
    }


class Lab(fixture.Trial):
    def __init__(self, *args):
        super().__init__(*args)
        self.data.update(
            pages={}, operations={}, resources={}, churn=[], concurrent=[], peers={}
        )
        del self.data["logs"], self.data["views"]

    @contextlib.contextmanager
    def running(self, pressure=False):
        # Discard bytes after the experiment. Never decode log lines or derive events from them.
        read, write = os.pipe()
        drain = None
        with (
            os.fdopen(read, "rb") as source,
            os.fdopen(write, "wb") as sink,
            subprocess.Popen(
                [self.exe, "run", "-c", self.cfg],
                cwd=self.folder,
                stdout=subprocess.DEVNULL,
                stderr=sink,
            ) as p,
        ):
            self.proc = Path(f"/proc/{p.pid}")
            try:
                deadline = time.monotonic() + 4
                while True:
                    check(p.poll() is None and time.monotonic() < deadline, "startup")
                    try:
                        with socket.create_connection(
                            (fixture.IP, self.https), timeout=1
                        ):
                            break
                    except OSError:
                        time.sleep(0.01)
                if pressure:

                    def resume():
                        nonlocal drain
                        sink.close()

                        def discard():
                            while source.read(65536):
                                pass

                        drain = threading.Thread(target=discard, daemon=True)
                        drain.start()

                    yield write, resume
                else:
                    yield
                self.ok("stop")
                check(p.wait(timeout=4) == 0, "shutdown")
                self.data["stopped"].append(
                    not self.sock.exists() and not self.proc.exists()
                )
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()
                if drain:
                    drain.join(2)
                    check(not drain.is_alive(), "stderr cleanup")

    def page(self, key, after=None, host=None, limit=256):
        flags = ["--json", "--limit", str(limit)]
        if after:
            flags.extend(["--after", after])
        if host:
            flags.extend(["--host", host])
        response = self.call("cert events", *flags)
        check(response.returncode in (0, 4), f"page {key}, exit {response.returncode}")
        data = json.loads(response.stdout)
        self.data["pages"][key] = dict(data, exit=response.returncode)
        return data["next_cursor"]

    def operation(self, key, cmd="cert reload", *, reject=False):
        start = utc()
        proc = self.call(cmd)
        self.data["operations"][key] = {
            "begin_ms": start,
            "end_ms": utc(),
            "cmd": cmd,
            "exit": proc.returncode,
            "batch": json.loads(proc.stdout)
            if not reject and cmd == "cert reload"
            else None,
        }
        check((proc.returncode != 0) == reject, key)

    def stage(self, key):
        order, w, c = next(s[1:] for s in STAGES if s[0] == key)
        self.configure(key, order, w, c, buffer=1)
        if key != "base":
            self.operation(key, "reload", reject=key == "invalid")

    def status(self, key):
        proc = self.call("cert status", "--check", "--json")
        data = json.loads(proc.stdout)
        metrics = self.metrics()
        rows = {}
        for row in data["certificates"]:
            i = row["site"]
            if row["source"] == "off":
                continue
            rows[row["host"]] = {
                "risk": row["risk"],
                "site": i,
                "leaf": row["fingerprint_sha256"],
                "identity": int(
                    metrics[f'certificate_identity{{site="{i}",source="manual"}}']
                ),
            }
        check(
            not any(metrics[k] for k in metrics if k.startswith("acme_")),
            "unexpected order",
        )
        self.data.setdefault("samples", {})[key] = {
            "generation": data["generation"],
            "exit": proc.returncode,
            "rows": rows,
            "drops": int(metrics["certificate_event_drops_total"]),
            "lag": metrics["certificate_observer_lag_seconds"],
            "recovered": int(metrics["certificate_recoveries_total"]),
            "critical": int(metrics['certificate_transitions_total{risk="critical"}']),
        }

    def resources(self, label):
        deadline = time.monotonic() + 2
        while True:
            state = json.loads(self.ok("status"))
            counts = {
                k: state[k]
                for k in (
                    "retired_generations",
                    "runtime_tasks",
                    "connections",
                    "active_requests",
                )
            }
            mem = (self.proc / "smaps_rollup").read_text()
            counts.update(
                fds=len(list((self.proc / "fd").iterdir())),
                pss_kib=int(mem.split("Pss:")[1].split()[0]),
                rss_kib=int(mem.split("Rss:")[1].split()[0]),
            )
            self.data["resources"][label] = counts
            if label != "idle":
                break
            baseline = self.data["resources"]["base"]
            if not any(
                counts[k]
                for k in ("retired_generations", "connections", "active_requests")
            ) and all(counts[k] <= baseline[k] + 2 for k in ("runtime_tasks", "fds")):
                break
            check(time.monotonic() < deadline, "idle resources")
            time.sleep(0.02)

    def silence(self, write, resume):
        self.handshake("before", "A")
        self.handshake("other_before", "B")
        self.status("before")
        self.resources("base")
        cursor = self.page("empty")
        self.data["silent_start"] = self.now()
        # Separate file description, so the server remains a *blocking* writer.
        fd = os.open(f"/proc/self/fd/{write}", os.O_WRONLY | os.O_NONBLOCK)
        try:
            capacity = fcntl.fcntl(fd, fcntl.F_GETPIPE_SZ)
            for block in [4096, 1]:
                with contextlib.suppress(BlockingIOError):
                    while True:
                        os.write(fd, b" " * block)
            self.data["full_pipe_bytes"] = capacity
        finally:
            os.close(fd)
        end = self.data["leaves"]["A1"]["end"] * 1000
        delay = (end - 2000 - utc()) / 1000
        check(0 < delay <= 8, "silent interval")
        time.sleep(delay)
        self.handshake("during", "A")
        self.handshake("other_during", "B")
        self.install("A2")
        self.operation("restore")
        self.data["silent_end"] = self.now()
        self.status("after")
        self.handshake("after", "A")
        self.handshake("other_after", "B")
        self.page("missed", cursor)
        self.data["operator"] = self.ok(
            "cert events", "--host", HOST["A"], "--limit", "20"
        ).decode()
        resume()
        check_missed(self.data)
        print("현재 두 사이트 정상 · 직전 긴급 이력", flush=True)
        print(self.data["operator"], flush=True)
        return cursor

    def lifecycle(self, start):
        self.stage("prepare")
        self.install("A3")
        self.install("B", wrong=True)
        self.operation("reject", reject=True)
        self.handshake("kept", "A")
        self.handshake("other_kept", "B")
        self.install("B")
        self.operation("pair")
        self.handshake("pair", "A")
        self.operation("same")
        self.install("A2")
        self.operation("long")
        self.handshake("long", "A")
        self.stage("tighten")
        self.handshake("policy", "A")
        self.stage("repeat")
        self.stage("move")
        self.status("move")
        self.stage("invalid")
        self.status("refused")
        self.stage("disable")
        self.handshake("disabled", "C")
        self.stage("delete")
        self.status("delete")
        self.handshake("deleted", "A")
        self.page("deleted", start, HOST["A"])
        self.stage("add")
        self.handshake("readded", "A")
        self.stage("relax")
        self.handshake("relax", "A")
        self.status("relax")
        end = self.page("all", start)
        a = self.page("first", start, HOST["A"], 2)
        self.page("repeat", start, HOST["A"], 2)
        self.page("next", a, HOST["A"], 2)
        self.page("no_match", start, "absent.test", 1)
        self.page("recent", limit=3)
        return end

    def admin(self):
        stream = socket.socket(socket.AF_UNIX)
        stream.settimeout(2)
        fd = os.open(self.sock.parent, os.O_DIRECTORY)
        try:
            stream.connect(f"/proc/self/fd/{fd}/{self.sock.name}")
        finally:
            os.close(fd)
        return stream

    def churn(self, n):
        for _ in range(n):
            check(self.now() < 42_000_000, "churn time")
            key = "B2" if len(self.data["churn"]) % 2 == 0 else "B"
            self.install(key)
            start = utc()
            result = json.loads(self.ok("cert reload"))
            self.data["churn"].append(
                [key, start, utc(), result["changed"], result["generation"]]
            )

    def concurrent(self):
        def reader():
            buf = []
            for _ in range(15):
                with self.admin() as s:
                    s.sendall(b"cert events\n")
                    with s.makefile("rb") as f:
                        check(f.readline() == b"OK\n", "snapshot header")
                        raw = f.read()
                reply = json.loads(raw)
                events = reply["events"]
                tail = events[-1]["seq"]
                check(
                    len(events) == CAPACITY
                    and [r["seq"] for r in events] == list(range(tail - 255, tail + 1)),
                    "snapshot continuity",
                )
                buf.append([tail, len(raw) + 3])
            return buf

        with contextlib.ExitStack() as stack:
            held = []
            for _ in range(4):
                s = stack.enter_context(self.admin())
                held.append(s)
                s.sendall(b"cert events\n")
                check(s.recv(1) == b"O", "slow reader")
            with ThreadPoolExecutor(max_workers=3) as pool:
                jobs = [pool.submit(reader) for _ in range(3)]
                for _ in range(6):
                    with self.admin() as s:
                        s.sendall(b"cert events\n")
                self.resources("busy")
                self.handshake("busy", "A")
                self.operation("concurrent", "reload")
                self.churn(4)
                self.data["concurrent"] = [j.result() for j in jobs]
            for s in held:
                with s.makefile("rb") as f:
                    check(
                        json.loads((b"O" + f.read()).split(b"\n", 1)[1])["latest"]
                        == 257,
                        "slow snapshot",
                    )

    def retention(self, start, after):
        self.churn(242)
        cursor = self.page("almost", after)
        self.churn(1)
        cursor = self.page("full", cursor)
        self.resources("full")
        first = self.page("small", start, limit=1)
        self.churn(1)
        cursor = self.page("over", cursor)
        self.page("lost_one", start, limit=1)
        self.page("still_valid", first, limit=1)
        self.concurrent()
        self.churn(252)
        cursor = self.page("twice", cursor)
        self.resources("twice")
        self.churn(2)
        end = self.page("end", cursor)
        self.page("stale", first, limit=2)
        self.page("historic_loss", start, HOST["A"])
        self.page("no_baseline", host=HOST["A"])
        self.handshake("full", "B")
        self.resources("idle")
        return end

    def demo(self):
        self.stage("base")
        for k, ttl in [
            ("A2", 900),
            ("A3", 90),
            ("B", 3600),
            ("B2", 90),
            ("C", 90),
            ("A1", 9),
        ]:
            self.leaf(k, ttl)
            if k in ("A1", "B", "C"):
                self.install(k)
        self.ok("check")
        with (
            contextlib.ExitStack() as exit_stack,
            self.running(True) as (write, resume),
        ):
            start = self.silence(write, resume)
            after = self.lifecycle(start)
            tail = self.retention(start, after)
            for payload in [b"cert eve", b"cert events\n"]:
                client = exit_stack.enter_context(self.admin())
                client.sendall(payload)
            self.resources("stopping")
        with self.running():
            self.page("restart", tail)
            baseline = self.page("baseline")
            self.handshake("restart", "A")
            self.install("B2")
            self.operation("fresh")
            self.page("follow", baseline)


def check_missed(d):
    before, after = (d["samples"][k] for k in ("before", "after"))
    a, b = d["silent_start"], d["silent_end"]
    check(
        [c["cmd"] for c in d["calls"] if c["start"] < b and c["end"] > a]
        == ["cert reload"],
        "unexpected control traffic",
    )
    check(
        before["generation"] == after["generation"] == 1
        and before["exit"] == after["exit"] == 0,
        "healthy both ends",
    )
    for sample in [before, after]:
        check(
            {k: v["risk"] for k, v in sample["rows"].items()}
            == {HOST["A"]: "normal", HOST["B"]: "normal"},
            "healthy SNI",
        )
    check(
        d["full_pipe_bytes"] > 0
        and after["drops"] > before["drops"]
        and after["lag"] > 0
        and after["critical"] - before["critical"] == 1,
        "log losses and incident counts",
    )
    events = d["pages"]["missed"]["events"]
    check(
        [e["risk"] for e in events] == ["warning", "critical", "normal"]
        and all(e["host"] == HOST["A"] for e in events),
        "history during pressure",
    )
    check(
        "critical" in d["operator"]
        and HOST["A"] in d["operator"]
        and HOST["B"] not in d["operator"],
        "human output",
    )
    check(
        events[1]["at_ms"]
        <= d["peers"]["during"]["utc"]
        <= events[2]["at_ms"]
        <= d["peers"]["after"]["utc"],
        "recovery and TLS timing",
    )
    return {
        "transitions": events,
        "log_drop_delta": after["drops"] - before["drops"],
        "critical_ms": events[2]["elapsed_ms"] - events[1]["elapsed_ms"],
        "no_queries_us": b - a,
    }


def verify_pages(d):
    pages = d["pages"]
    run = pages["empty"]["run_id"]
    fresh = pages["baseline"]["run_id"]
    check(run != fresh and len(run) == len(fresh) == 32, "execution change")
    ledger = []
    for key in ("all", "almost", "full", "over", "twice", "end"):
        ledger.extend(pages[key]["events"])
    check([r["seq"] for r in ledger] == list(range(1, 516)), "continuity")
    check(
        all(r["run_id"] == run for r in ledger)
        and [r["elapsed_ms"] for r in ledger]
        == sorted(r["elapsed_ms"] for r in ledger),
        "execution and monotonic order",
    )

    def page(
        key, latest, seqs, *, run_id=run, gap="none", missing=0, more=False, tail=None
    ):
        p = pages[key]
        check(
            p["run_id"] == run_id and p["version"] == 1 and p["capacity"] == CAPACITY,
            key + " identity",
        )
        check(
            p["oldest"] == (max(1, latest - 255) if latest else None)
            and p["latest"] == latest
            and p["overwritten"] == max(0, latest - CAPACITY),
            key + " retention",
        )
        check(
            p["gap"] == gap
            and p["missing"] == missing
            and p["exit"] == (4 if gap in ("overwritten", "restart") else 0),
            key + " gap",
        )
        check(
            p["has_more"] == more
            and p["next_cursor"] == f"{run_id}:{latest if tail is None else tail}",
            key + " cursor",
        )
        if run_id == run:
            # Only the same lifetime and still-retained, matching predecessor
            # can supply elapsed time. CLI filters are applied after this step.
            previous = {}
            expected = []
            for row in ledger[max(0, latest - CAPACITY) : latest]:
                prior = previous.get(row["identity"])
                duration = None
                if (
                    prior is not None
                    and prior["risk"] in ("warning", "critical", "unavailable")
                    and row["risk"] != "unmonitored"
                ):
                    duration = row["elapsed_ms"] - prior["elapsed_ms"]
                if row["seq"] in seqs:
                    expected.append(dict(row, previous_duration_ms=duration))
                previous[row["identity"]] = row
            check(p["events"] == expected, key + " content")
        else:
            check(
                [r["seq"] for r in p["events"]] == seqs
                and all(r["run_id"] == fresh for r in p["events"]),
                key + " restart",
            )

    page("empty", 0, [], gap="initial", missing=None)
    page("missed", 3, [1, 2, 3])
    a = [i for i in range(1, 14) if ledger[i - 1]["host"] == HOST["A"]]
    page("deleted", 11, a[:-2])
    page("all", 13, range(1, 14))
    for key in ("first", "repeat"):
        page(key, 13, a[:2], tail=2, more=True)
    page("next", 13, a[2:4], tail=a[4] - 1, more=True)
    page("no_match", 13, [])
    page("recent", 13, [11, 12, 13], gap="initial", missing=None)
    check(pages["recent"]["older_available"], "older initial records")
    page("almost", 255, range(14, 256))
    page("full", 256, [256])
    page("small", 256, [1], tail=1, more=True)
    page("over", 257, [257])
    page("lost_one", 257, [2], gap="overwritten", missing=1, more=True, tail=2)
    page("still_valid", 257, [2], more=True, tail=2)
    page("twice", 513, range(258, 514))
    page("end", 515, [514, 515])
    page("stale", 515, [260, 261], gap="overwritten", missing=258, more=True, tail=261)
    page("historic_loss", 515, [], gap="overwritten", missing=259)
    page("no_baseline", 515, [], gap="initial", missing=None)
    page("restart", 0, [], run_id=fresh, gap="restart", missing=None)
    page("baseline", 0, [], run_id=fresh, gap="initial", missing=None)
    page("follow", 1, [1], run_id=fresh)
    return ledger


def verify_events(d, ledger):
    samples = d["samples"]

    def ident(key, host):
        return samples[key]["rows"][HOST[host]]["identity"]

    a, b, c, new = (
        ident("before", "A"),
        ident("before", "B"),
        ident("move", "C"),
        ident("relax", "A"),
    )
    check(len({a, b, c, new}) == 4 and min(a, b, c, new) > 0, "separate identities")
    check(
        ident("move", "A") == ident("after", "A") == a
        and all(ident(k, "B") == b for k in samples),
        "continuous assignments",
    )
    check(
        samples["move"]["generation"] == samples["refused"]["generation"] == 5
        and samples["move"]["rows"] == samples["refused"]["rows"],
        "invalid policy preserved",
    )
    check(
        samples["move"]["recovered"] == samples["delete"]["recovered"] == 3
        and samples["relax"]["recovered"] == 4,
        "no removal recovery",
    )
    check(
        samples["delete"]["generation"] == 7
        and set(samples["delete"]["rows"]) == {HOST["B"]},
        "deleted",
    )
    ids = {"A": a, "B": b, "C": c}

    def fact(row, expected, identity):
        gen, site, leaf, version, prev, current, trigger = expected
        check(
            (
                row["generation"],
                row["site"],
                row["host"],
                row["version"],
                row["previous"],
                row["risk"],
                row["trigger"],
                row["identity"],
                row["source"],
            )
            == (
                gen,
                site,
                HOST[leaf[0]],
                version,
                prev,
                current,
                trigger,
                identity,
                "manual",
            ),
            "transition " + str(row["seq"]),
        )
        off = current == "unmonitored"
        check(
            row["ended_in_generation"] == (gen + 1 if off else None)
            and row["available"] is (None if off else True)
            and row["retry_margin_seconds"] is None,
            "availability and lifetime",
        )
        if off:
            check(
                row["not_after"] is None
                and row["remaining_seconds"] is None
                and not row["risk_reasons"],
                "retired facts",
            )
            return
        end = d["leaves"][leaf]["end"]
        check(
            row["not_after"] == end
            and row["remaining_seconds"] == end - row["at_ms"] // 1000 > 0,
            "remaining lifetime",
        )
        because = {
            "critical": ["imminent"],
            "warning": ["replacement_failed" if leaf == "B" else "expiring"],
            "normal": [],
        }
        check(row["risk_reasons"] == because[current], "cause")
        check(
            row["failure_stage"]
            == ("manual" if because[current] == ["replacement_failed"] else None),
            "manual failure stage",
        )

    seq = 0
    reasons = {}
    for name, group in EXPECTED.items():
        events = ledger[seq : seq + len(group)]
        seq += len(group)
        check(len({e["at_ms"] for e in events}) == 1, "same publication UTC")
        for row, want in zip(
            sorted(events, key=lambda r: r["site"]),
            sorted(group, key=lambda g: g[1]),
            strict=True,
        ):
            key = want[2][0]
            identity = new if name in ("add", "relax") else ids[key]
            fact(row, want, identity)
            check(
                row["previous_reasons"] == reasons.get(identity, []), "previous cause"
            )
            reasons[identity] = row["risk_reasons"]
            if name.startswith("deadline"):
                target = d["leaves"]["A1"]["end"] - (6 if name == "deadline1" else 3)
                check(0 <= row["at_ms"] - 1000 * target <= 1500, "UTC deadline")
            else:
                op = d["operations"][name]
                check(
                    op["begin_ms"] <= row["at_ms"] <= op["end_ms"],
                    "controlled operation",
                )
    check(len(d["churn"]) == 502, "swap count")
    for i, (row, change) in enumerate(zip(ledger[seq:], d["churn"], strict=True), 1):
        leaf, begin, end, changed, gen = change
        check(
            begin <= row["at_ms"] <= end
            and changed == 1
            and gen == (9 if i <= 244 else 10)
            and leaf == ("B2" if i % 2 else "B"),
            "B publication",
        )
        prev, level = ("normal", "critical") if i % 2 else ("critical", "normal")
        version = 1 + i - (244 if gen == 10 else 0)
        fact(row, (gen, 1, leaf, version, prev, level, "manual_reload"), b)
        check(row["previous_reasons"] == ([] if i % 2 else ["imminent"]), "B cause")
    follow = d["pages"]["follow"]["events"][0]
    check(
        follow["identity"] != b
        and d["operations"]["fresh"]["begin_ms"]
        <= follow["at_ms"]
        <= d["operations"]["fresh"]["end_ms"],
        "new process",
    )
    fact(
        follow,
        (1, 1, "B2", 2, "normal", "critical", "manual_reload"),
        follow["identity"],
    )


def evaluate(d):
    check(
        d["elapsed_us"] < BUDGET * 1_000_000 and d["stopped"] == [True, True],
        "time and shutdown",
    )
    for label, order, w, c in STAGES:
        cfg = d["config"][label]
        check(
            (cfg["order"], cfg["warning"], cfg["critical"], cfg["buffer"])
            == (order, w, c, 1),
            label + " policy",
        )
    for key, op in d["operations"].items():
        check((op["exit"] != 0) == (key in ("reject", "invalid")), key + " acceptance")
    for key, n in [("restore", 1), ("pair", 1), ("same", 0), ("long", 1), ("fresh", 1)]:
        check(d["operations"][key]["batch"]["changed"] == n, key + " batch")
    for label, k in VERIFIED.items():
        row = d["peers"][label]
        leaf = d["leaves"][k]
        check(
            row["result"] == "verified"
            and not row["resumed"]
            and row["matched"]
            and row["host"] == HOST[k[0]]
            and row["fingerprint"] == leaf["fp"]
            and row["alpn"] == "http/1.1"
            and row["status"] == 200
            and leaf["start"] <= row["utc"] // 1000 < leaf["end"],
            label + " full TLS",
        )
    for label, k in [("deleted", "A"), ("disabled", "C")]:
        row = d["peers"][label]
        check(row["result"] == "refused" and row["host"] == HOST[k], label + " denied")
    missed = check_missed(d)
    ledger = verify_pages(d)
    verify_events(d, ledger)
    stats = d["resources"]
    idle, base = stats["idle"], stats["base"]
    check(
        len(d["concurrent"]) == 3
        and all(
            len(batch) == 15
            and all(
                257 <= latest <= 261 and 0 < size <= 1 << 20 for latest, size in batch
            )
            for batch in d["concurrent"]
        ),
        "concurrent snapshots",
    )
    check(
        not any(
            idle[k] for k in ("retired_generations", "active_requests", "connections")
        )
        and all(idle[k] <= base[k] + 2 for k in ("fds", "runtime_tasks"))
        and idle["pss_kib"] < base["pss_kib"] + 65536,
        "idle bounds",
    )
    return {
        "passed": list(CONTRACTS),
        "resolved": missed,
        "resources": stats,
        "max_wire": max(size for batch in d["concurrent"] for _, size in batch),
        "verified": len(VERIFIED),
        "events": len(ledger),
        "missing": d["pages"]["historic_loss"]["missing"],
    }


def audit(path):
    d = json.loads(path.read_text())
    spec = json.loads(path.with_suffix(".plan.json").read_text())
    check(
        spec == json.loads(json.dumps(plan(d["kubio_sha256"]))),
        "trial plan and sources",
    )
    result = evaluate(d)
    mutations = {
        "missing": lambda p: p["all"]["events"].pop(1),
        "duplicate": lambda p: p["full"]["events"].extend(p["full"]["events"]),
        "inversion": lambda p: p["twice"]["events"].reverse(),
        "host": lambda p: p["all"]["events"][7].update(host=HOST["B"]),
        "generation": lambda p: p["all"]["events"][9].update(generation=6),
        "run": lambda p: p["almost"]["events"][9].update(run_id=p["restart"]["run_id"]),
        "false_clear": lambda p: p["all"]["events"][10].update(risk="normal"),
        "hidden_loss": lambda p: p["historic_loss"].update(
            gap="none", missing=0, exit=0
        ),
        "wrong_cursor": lambda p: p["next"].update(next_cursor=p["all"]["next_cursor"]),
        "truncated_page": lambda p: p["first"]["events"].pop(),
    }
    for name, change in mutations.items():
        altered = copy.deepcopy(d)
        change(altered["pages"])
        try:
            evaluate(altered)
        except ValueError:
            continue
        raise ValueError("missed mutation " + name)
    result["mutations"] = list(mutations)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for k in ("kubio", "output", "audit"):
        parser.add_argument("--" + k, type=Path)
    parser.add_argument("--dry-run", "--plan", action="store_true")
    args = parser.parse_args()
    if args.audit:
        print(json.dumps(audit(args.audit), sort_keys=True))
        return
    if not args.kubio:
        parser.error("--kubio required")
    exe = args.kubio.resolve(strict=True)
    expected = plan(sha(exe.read_bytes()))
    if args.output:
        seal = args.output.with_suffix(".plan.json")
        check(not args.output.exists(), "use fresh output")
        if args.dry_run:
            fixture.dump(seal, expected)
        else:
            check(
                json.loads(seal.read_text()) == json.loads(json.dumps(expected)),
                "run --dry-run before execution",
            )
    if args.dry_run:
        print(json.dumps(expected, sort_keys=True))
        return
    os.umask(0o077)
    os.environ.pop("SSLKEYLOGFILE", None)
    with tempfile.TemporaryDirectory(prefix="m34.") as folder:
        lab = Lab(Path(folder), exe)
        d = lab.data
        d["kubio_sha256"] = expected["kubio_sha256"]
        try:
            lab.demo()
        finally:
            d["elapsed_us"] = lab.now()
            if args.output:
                with args.output.open("x") as out:
                    print(
                        json.dumps(d, separators=(",", ":"), sort_keys=True), file=out
                    )
    verdict = evaluate(d)
    restored = verdict["resolved"]
    event = restored["transitions"][1]
    when = datetime.fromtimestamp(event["at_ms"] / 1000, UTC).isoformat(
        timespec="milliseconds"
    )
    print(
        f"{when} 긴급 진입 · {restored['critical_ms']}ms 뒤 해제 · 제공 불가 진입 없음"
    )
    print(f"로그 누락 {restored['log_drop_delta']}건 · 당시 이력 누락 0건")
    print(
        f"이후 전역 보관 범위 260~515 · 시작 커서 이후 {verdict['missing']}건 소실 · 사이트별 누락 수 미상"
    )
    print("재시작 뒤 이전 실행의 누락 수 미상 · 새 기준점 수신 후 1번 사건 확인")


if __name__ == "__main__":
    main()
