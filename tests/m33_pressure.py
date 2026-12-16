"""Repeat the M32 HTTP-01 + order case with an unread, full stderr pipe."""

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import m32_orders as base
from m32_order_audit import renewal, require

sys.path.insert(0, str(base.ROOT / "examples/m33"))
from demo import filled_pipe

EXPECT = "One log slot, no pipe reads through both ACME orders and all ten requests. Require positive drops and >=10s writer lag, no third order, M32 client, SSE, authentication, POST and exclusion receipts unchanged."


class Blocked(base.Site):
    @contextlib.contextmanager
    def run(self):
        self.path.write_text(
            self.path.read_text() + "\n[server.limits]\nlog_buffer = 1\n"
        )
        self.data["config"] = base.sha(self.path)
        self.cmd("check")
        with filled_pipe() as (reader, writer):
            proc = subprocess.Popen(
                [self.kubio, "run", "-c", self.path],
                stdout=subprocess.DEVNULL,
                stderr=writer,
            )
            try:
                first = base.until(
                    lambda: self.sample("initial", lambda c: c["available"]),
                    12,
                    "first issuance",
                )
                yield first

                def quiet():
                    s = self.sample("quiet")
                    return s and not (s["active"] or s["in_use"] or s["waiting"])

                base.until(quiet, 3, "quiet")
                raw = subprocess.check_output(
                    [self.kubio, "metrics", "-c", self.path],
                    timeout=3,
                    stderr=subprocess.DEVNULL,
                )
                self.data["secret_hits"] += self.lab.secret_hits(raw)
                self.data["blocked"] = {
                    k.decode(): float(v)
                    for k, v in re.findall(
                        rb"(?m)^kubio_certificate_(observer_lag_seconds|event_drops_total) ([0-9.]+)$",
                        raw,
                    )
                }
                self.data["drain_us"] = self.lab.now()
                os.read(reader, 16384)
                self.cmd("stop")
                require(proc.wait(timeout=5) == 0, "stop")
                os.set_blocking(reader, False)
                with contextlib.suppress(BlockingIOError):
                    while data := os.read(reader, 65536):
                        self.data["secret_hits"] += self.lab.secret_hits(data)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()


def audit(path):
    spec = json.loads(path.with_suffix(".plan.json").read_text())
    data = json.loads(path.read_text())
    result = renewal(data)
    stats = data["blocked"]
    require(
        spec["expected"] == base.oracle.expected() and spec["stress"] == EXPECT,
        "stress contract",
    )
    require(
        stats["event_drops_total"] >= 1
        and stats["observer_lag_seconds"] >= 10
        and data["drain_us"] >= data["samples"]["quiet"]["end"],
        "blocked until quiet",
    )
    return {
        **stats,
        "ca": result["ca"],
        "targets": result["targets"],
        "drain_us": data["drain_us"],
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--kubio", type=Path, required=True)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    exe = args.kubio.resolve()
    out = args.output
    spec = base.plan(exe)
    spec.update(
        schema="m33-pressure",
        stress=EXPECT,
        cap_s=42,
        estimate_s={"setup": 3, "test": 25, "cleanup": 3},
    )
    for name in ("tests/m33_pressure.py", "examples/m33/demo.py"):
        spec["files"][name] = base.sha(base.ROOT / name)
    seal = out.with_suffix(".plan.json")
    if args.dry_run:
        with seal.open("x") as f:
            print(json.dumps(spec, sort_keys=True, indent=2), file=f)
        return
    require(not out.exists() and json.loads(seal.read_text()) == spec, "dry run")
    with tempfile.TemporaryDirectory() as tmp, base.Peers(base.HOST) as lab:
        folder = Path(tmp)
        http, https = base.ports(2)
        with base.pebble(folder, http, https, lifetime=22, challenge="http-01") as ca:
            site = Blocked(folder, exe, lab, http, https, ca, base.WINDOW)
            site.automatic()
    require(not lab.secret_hits(json.dumps(site.data).encode()), "private marker")
    with out.open("x") as f:
        print(json.dumps(site.data, sort_keys=True, indent=2), file=f)
    print(json.dumps(audit(out)))


if __name__ == "__main__":
    main()
