"""Isolate passive exclusion between two successful active checks of B."""

import argparse
import contextlib
import http.server
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/m30"))
import baseline
import demo
import lab
from lab import IP, ref, require, tls
from m28_fault_peers import listen

FAULTS = {"refused": 502, "drop": 502, "503": 503, "delay": 200}
# Start at B in all three arms. M29 and M30 need one successful A to align.
AFTER = {"C": "CAB", "M29": "CAC", "K": "CAB"}


def plan(files):
    return {
        "schema": "m30-active-window-1",
        "tools": {k: {"path": str(v), "sha256": ref.sha(v)} for k, v in files.items()},
        "estimate_s": {"setup": 2, "configuration": 2, "windows": 13, "cleanup": 2},
        "cap_s": 28,
        "interval_ms": 900,
        "timeout_ms": 100,
        "header_wait_ms": 150,
        "expect": "Between successful active probes, B refuses, closes before headers after a full POST, returns 503, or responds after 150 ms. Require one auth, at most one delivery. Reopen before three subsequent calls. No active result may intervene. Recheck after B returns.",
        "responses": FAULTS,
        "next_three_after_failure": AFTER,
        "next_three_after_delay": "CAB",
        "post_recovery": "all three",
    }


class Window(lab.Lab):
    fault = None

    def handler(self, origin):
        trial = self

        class Handler(super().handler(origin)):
            def reply(self, status, data=b"", fields=(), close=False):
                if self.command == "POST":
                    close = True
                    if origin == "B" and trial.fault:
                        item = trial.row["orders"][-1]
                        item["mode"] = trial.fault
                        self.close_connection = True
                        if trial.fault == "drop":
                            return
                        if trial.fault == "503":
                            status = 503
                        if trial.fault == "delay":
                            time.sleep(0.15)
                            item["before_headers"] = trial.now()
                super().reply(status, data, fields, close)

        return Handler

    @contextlib.contextmanager
    def secondary(self):
        with http.server.ThreadingHTTPServer(
            (IP, self.ports["B"]), self.handler("B"), bind_and_activate=False
        ) as srv:
            srv.server_bind()
            with listen(srv):
                yield


def exercise(root, tools, rows):
    ports = lab.prepare(root)
    source = root / "Caddyfile"
    ref.stage(source, lab.source(ports, "ABC").replace("250ms", "900ms"))
    for arm in AFTER:
        exe = tools[arm]
        data = rows[arm] = {"input": ref.sha(source)}
        test = Window(root, ports, data)
        cfg = root / "site.toml"
        if arm == "C":
            cfg = source
            args = ["--config", cfg]
            for action in ("adapt", "validate"):
                ref.command(root, exe, action, *args)
        else:
            args = ["-c", cfg]
            if arm == "M29":
                ref.stage(
                    cfg,
                    baseline.native(ports).replace(
                        "interval_ms=250", "interval_ms=900"
                    ),
                )
            else:
                demo.convert(test, exe, tools["cli"], source, "v1", "rr3")
                (root / "v1.toml").replace(cfg)
            ref.command(root, exe, "check", *args)
        data["startup"] = ref.sha(cfg)
        with contextlib.ExitStack() as stack:
            stack.enter_context(test.peers("AC"))
            initial = contextlib.ExitStack()
            stack.callback(initial.close)
            initial.enter_context(test.secondary())
            stack.enter_context(
                ref.process(root, [exe, "run", *args], data, test.private)
            )
            sock = stack.enter_context(tls.wait_for(test.connect, 2))

            def phase(name, wait="", test=test, arm=arm, exe=exe, cfg=cfg):
                return test.phase(name, "", wait, None if arm == "C" else exe, cfg)

            # Use a fresh probe interval per failure so the cursor is measured
            # by actual receipts instead of assumed after M29 skipped B.
            phase("ready", "ABC")
            if arm != "C":
                test.request(sock)
            for name in FAULTS:
                if name != "refused":
                    # Finish the cycle at A. Any call that changes cursor
                    # alignment is counted as a separate control receipt.
                    for _ in range(3):
                        if data["orders"][-1]["target"] == "A":
                            break
                        test.request(sock)
                    require(data["orders"][-1]["target"] == "A", "align")
                phase(name)
                test.fault = name
                if name == "refused":
                    initial.close()
                test.request(sock)
                if name == "refused":
                    stack.enter_context(test.secondary())
                test.fault = None
                phase(name + "-after")
                for _ in range(3):
                    test.request(sock)
                phase(name + "-probe", "ABC")
                for _ in range(3):
                    test.request(sock)
        data["secret_hits"] = ref.hits(json.dumps(data).encode(), test.private)


def audit(path):
    raw = json.loads(path.read_text())
    spec = path.with_suffix(".plan.json")
    sealed = json.loads(spec.read_text())
    require(raw["seal"] == ref.sha(spec) and plan({}) == sealed | {"tools": {}}, "plan")
    rows = raw["arms"]
    require(
        len({r["input"] for r in rows.values()}) == 1
        and rows["C"]["startup"] == rows["K"]["artifacts"]["v1"]["input"],
        "same source",
    )
    require(
        rows["K"]["artifacts"]["v1"]["outputs"] == [rows["K"]["startup"]] * 2,
        "same config",
    )
    summary = {}
    for arm, expected in AFTER.items():
        r = rows[arm]
        require(r["exit"] == r["log_secret_hits"] == r["secret_hits"] == 0, "privacy")
        clients = r["clients"]
        ids = list(range(1, len(clients) + 1))
        require(
            ids == [c["id"] for c in clients] == [a["id"] for a in r["auth"]],
            "one auth",
        )
        require(
            all(
                a["status"] == 204
                and a["user"] == c["user"]
                and c["start"] <= a["us"] <= c["end"]
                and all(a[k] for k in ("uri", "host", "input", "empty", "forwarded"))
                for a, c in zip(r["auth"], clients, strict=True)
            ),
            "gateway",
        )
        phases = {p["label"]: p for p in r["phases"]}
        refused = phases["refused"]["begin"] + 1
        require(
            [b["id"] for b in r["orders"]] == [i for i in ids if i != refused],
            "no replay",
        )
        dest = {b["id"]: b["target"] for b in r["orders"]}
        require(
            all(
                b["method"] == "POST"
                and all(b[k] for k in ("host", "identity", "body", "uri"))
                and not b["private"]
                and not b["probe"]
                and r["auth"][b["id"] - 1]["us"]
                <= b["us"]
                <= clients[b["id"] - 1]["end"]
                for b in r["orders"]
            ),
            "business",
        )
        require(
            all(
                p["status"] == 200
                and p["probe"]
                and p["host"]
                and p["empty"]
                and not p["private"]
                for p in r["probes"]
            ),
            "probe",
        )
        summary[arm] = {}
        statuses = dict.fromkeys(ids, 200)
        for mode, code in FAULTS.items():
            start = phases[mode]["begin"] + 1
            after = phases[mode + "-after"]
            finish = phases[mode + "-probe"]
            statuses[start] = code
            require(after["begin"] == start and finish["begin"] == start + 3, "window")
            low = clients[start - 1]["start"]
            require(
                any(p["target"] == "B" and p.get("eof", low) < low for p in r["probes"])
                and any(
                    p["target"] == "B"
                    and finish["start"]
                    < p["us"]
                    <= p.get("eof", finish["sample"] + 1)
                    <= finish["sample"]
                    for p in r["probes"]
                )
                and not any(
                    p["target"] == "B" and low <= p["us"] <= clients[start + 2]["end"]
                    for p in r["probes"]
                ),
                "uninterrupted successful probes",
            )
            if mode != "refused":
                b = next(b for b in r["orders"] if b["id"] == start)
                require(b["mode"] == mode and b["target"] == "B", mode)
                if mode == "delay":
                    require(b["before_headers"] - b["us"] >= 150000, mode)
            seq = "".join(dest[i] for i in range(start + 1, start + 4))
            post = "".join(dest[i] for i in range(start + 4, start + 7))
            require(
                seq == ("CAB" if mode == "delay" else expected)
                and sorted(post) == list("ABC"),
                arm + mode,
            )
            if arm != "C":
                require(
                    [True, arm != "M29" or mode == "delay", True] in after["targets"]
                    and [True] * 3 in finish["targets"],
                    mode,
                )
            summary[arm][mode] = {
                "status": clients[start - 1]["status"],
                "next": seq,
                "after_probe": post,
                "receipt": dest.get(start),
            }
        require(
            [statuses[i] for i in ids] == [c["status"] for c in clients], "statuses"
        )
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for arg in ["audit", "output", "kubio", "cli"]:
        parser.add_argument("--" + arg, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    a = parser.parse_args()
    if a.audit:
        print(json.dumps(audit(a.audit)))
    else:
        files = {
            "C": ref.CADDY,
            "M29": Path("dist/m29/kubio").resolve(),
            "K": a.kubio,
            "cli": a.cli,
        }
        seal = a.output.with_suffix(".plan.json")
        if a.dry_run:
            ref.stage(seal, json.dumps(plan(files), indent=2))
        else:
            require(plan(files) == json.loads(seal.read_text()), "plan")
            doc = {"seal": ref.sha(seal), "arms": {}}
            try:
                with tempfile.TemporaryDirectory(
                    dir=os.environ["KUBIO_WORK"]
                ) as folder:
                    exercise(Path(folder), files, doc["arms"])
            finally:
                ref.stage(a.output, json.dumps(doc, indent=2))
            print(json.dumps(audit(a.output)))
