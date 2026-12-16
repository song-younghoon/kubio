"""Observe a clean HTTP-01 renewal while stderr stalls and H2 SSE remains open."""

import argparse
import contextlib
import json
import os
import re
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path

import m32_order_audit as oracle
from m32_order_audit import require

CONTRACTS = {
    "HO1": "No normal issuance or clean renewal creates a risk transition. The initial history stays empty across all reads.",
    "HO2": "Exactly two CA orders despite concurrent history reads while the SSE on B intersects A's failure window.",
    "HO3": "With one log slot and stderr blocked through quiescence, observe at least one log drop and >=10s latency. No origin, identity or exclusion change.",
}


def save(path, data):
    with path.open("x") as out:
        print(json.dumps(data, indent=2), file=out)


def plan(exe, fixture):
    base = fixture.base
    spec = base.plan(exe)
    for name in (
        "tests/m33_pressure.py",
        "examples/m33/demo.py",
        "examples/m33/manual_audit.py",
        "tests/m34_orders.py",
        "tests/tls.py",
    ):
        spec["files"][name] = base.sha(base.ROOT / name)
    spec.update(
        schema="m34-orders-v1",
        history_contracts=CONTRACTS,
        stress=fixture.EXPECT,
        cap_s=28,
        estimate_s={"setup": 2, "test": 22, "cleanup": 2},
        controls="Run only the automatic renewal lane of M32 with the M33 pressure fixture. Reuse its 60ms guard and 1ms admin rounding.",
        history="Two readers poll every 250ms during the H2 stream. At least one read per reader must fit inside SSE delivery. Compare monotonic application observations on this host.",
    )
    return spec


def execute(exe, fixture):
    base = fixture.base

    class Observed(fixture.Blocked):
        def query(self):
            started = self.lab.now()
            reply = subprocess.run(
                [
                    self.kubio,
                    "cert",
                    "events",
                    "-c",
                    self.path,
                    "--json",
                    "--limit",
                    "256",
                ],
                check=False,
                capture_output=True,
                timeout=3,
            )
            end = self.lab.now()
            require(reply.returncode == 0 and not reply.stderr, "history control")
            return {"start": started, "end": end, "page": json.loads(reply.stdout)}

        def observe(self, stop):
            reads = []
            while not stop.wait(0.25):
                reads.append(self.query())
            return reads

        @contextlib.contextmanager
        def run(self):
            with super().run() as first:
                self.data["initial_page"] = self.query()
                self.stop = threading.Event()
                with ThreadPoolExecutor(max_workers=2) as self.pool:
                    try:
                        yield first
                    finally:
                        self.stop.set()
                    self.data["readers"] = [future.result() for future in self.pending]
                self.data["final_page"] = self.query()

        def sample(self, label, *args):
            result = super().sample(label, *args)
            if label == "held" and result:
                self.pending = [
                    self.pool.submit(self.observe, self.stop) for _ in range(2)
                ]
            return result

    with tempfile.TemporaryDirectory() as temp, base.Peers(base.HOST) as lab:
        folder = Path(temp)
        http, https = base.ports(2)
        with base.pebble(folder, http, https, lifetime=22, challenge="http-01") as ca:
            site = Observed(folder, exe, lab, http, https, ca, base.WINDOW)
            site.automatic()
    require(not lab.secret_hits(json.dumps(site.data).encode()), "private marker")
    return site.data


def verify(data):
    result = oracle.renewal(data)
    blocked = data["blocked"]
    points = data["samples"]
    initial = data["initial_page"]
    final = data["final_page"]
    page = initial["page"]
    require(
        blocked["event_drops_total"] >= 1
        and blocked["observer_lag_seconds"] >= 10
        and data["drain_us"] >= points["quiet"]["end"],
        "blocked through quiet",
    )
    require(
        points["initial"]["end"]
        <= initial["start"]
        <= initial["end"]
        <= data["tls"]["old"]["us"]
        and points["clear"]["end"]
        <= final["start"]
        <= final["end"]
        <= points["quiet"]["start"],
        "observation range",
    )
    require(
        re.fullmatch("[0-9a-f]{32}", page["run_id"])
        and page["version"] == 1
        and page["capacity"] == 256
        and page["events"] == []
        and page["latest"] == page["overwritten"] == 0
        and page["oldest"] is None
        and page["next_cursor"] == page["run_id"] + ":0"
        and page["has_more"] is False
        and page["gap"] == "initial"
        and page["missing"] is None
        and final["page"] == page,
        "no job history",
    )
    require(len(data["readers"]) == 2, "reader count")
    sse = data["client"][5]
    during = []
    for reads in data["readers"]:
        last = points["held"]["end"]
        for q in reads:
            require(
                last <= q["start"] <= q["end"] <= final["start"] and q["page"] == page,
                "history query",
            )
            last = q["end"]
        in_sse = [
            q for q in reads if sse["received"] < q["start"] and q["end"] < sse["ended"]
        ]
        require(
            in_sse and in_sse[0]["end"] < points["renewed"]["start"],
            "read during H2 SSE",
        )
        during.append(len(in_sse))
    result.update(
        passed=list(CONTRACTS),
        blocked=blocked,
        in_sse=during,
        total_reads=sum(map(len, data["readers"])) + 2,
        history_count=page["latest"],
    )
    return result


def audit(path):
    spec = json.loads(path.with_suffix(".plan.json").read_text())
    require(
        spec["expected"] == oracle.expected()
        and spec["history_contracts"] == CONTRACTS,
        "orders plan",
    )
    data = json.loads(path.read_text())
    result = verify(data)
    mutations = {
        "replayed-post": lambda r: r["orders"].append(r["orders"][0]),
        "extra-acme-order": lambda r: r["samples"]["quiet"]["ca"].update(orders=3),
        "identity-mix": lambda r: r["orders"][0].update(identity=False),
        "interrupted-sse": lambda r: r["client"][5].update(tail=False),
        "phantom-alert": lambda r: r["readers"][0][0]["page"].update(latest=1),
        "early-drain": lambda r: r.update(drain_us=0),
    }
    for name, edit in mutations.items():
        copy = deepcopy(data)
        edit(copy)
        try:
            verify(copy)
        except ValueError:
            continue
        raise ValueError("missed mutation " + name)
    result["mutations"] = list(mutations)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("output", "audit", "kubio"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    os.environ.pop("SSLKEYLOGFILE", None)
    if args.audit:
        print(json.dumps(audit(args.audit)))
        return
    if not args.kubio or not args.output:
        parser.error("--kubio and --output required")
    import m33_pressure

    exe = args.kubio.resolve()
    spec = plan(exe, m33_pressure)
    seal = args.output.with_suffix(".plan.json")
    if args.dry_run:
        save(seal, spec)
        print(json.dumps(spec))
        return
    require(
        not args.output.exists() and json.loads(seal.read_text()) == spec, "dry run"
    )
    save(args.output, execute(exe, m33_pressure))
    print(json.dumps(audit(args.output)))


if __name__ == "__main__":
    main()
