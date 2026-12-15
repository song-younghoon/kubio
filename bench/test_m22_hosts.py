"""Offline only. Replay a local M22 ledger inside synthetic host envelopes."""

import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import m22_hosts as hosts

ROOT = Path(__file__).parent / "results/m22"


def snapshot(host, epoch, offset, last):
    task = {
        "pid": 3,
        "start": 2,
        "affinity": host["cpus"],
        "cpu": 0,
        "name": "test",
        "runtime_ns": last * 1234,
        "runqueue_ns": last * 42,
        "slices": last,
        "voluntary_switches": 0,
        "involuntary_switches": 0,
        "migrations": 0,
    }
    return {
        "mono": offset + last * 3100 * hosts.MS,
        "utc": epoch + (-40 + 3100 * last) * hosts.MS,
        "user_system_ticks": last * 100,
        "pid": 3,
        "start": 2,
        "threads": {"3": task},
        "clock_ticks": {
            str(k): [last * 35, 0, 0, last * 275, 0, 0, 0, 0] for k in host["cpus"]
        },
    }


class OfflineHosts(unittest.TestCase):
    def setUp(self):
        self.m = json.loads((ROOT / "hosts.example.json").read_text())

    def test_dry_no_network(self):
        with (
            patch("socket.socket", side_effect=AssertionError),
            patch("subprocess.Popen", side_effect=AssertionError),
        ):
            self.assertEqual(hosts.plan(self.m)["roles"], ["origin", "proxy", "client"])
            self.m["arm"] = "direct"
            self.assertIsNone(hosts.plan(self.m)["proxy_toml"])
            self.assertEqual(hosts.endpoint(self.m, "client"), "origin")

    def test_reject_address_and_identity(self):
        for address in (
            "test.invalid",
            "127.0.0.1",
            "169.254.10.2",
            "192.0.2.12",
            "::1",
            "0.0.0.0",
            "100.64.1.3",
        ):
            with self.subTest(ip=address), self.assertRaises(ValueError):
                self.m["origin"]["ip"] = address
                hosts.plan(self.m)
        self.m["origin"]["ip"] = "172.16.1.2"
        self.m["origin"]["boot_sha256"] = self.m["client"]["boot_sha256"]
        with self.assertRaisesRegex(ValueError, "separate"):
            hosts.plan(self.m)

    def test_two_hosts(self):
        p = self.m["proxy"]
        self.m["origin"].update(ip=p["ip"], boot_sha256=p["boot_sha256"])
        with self.assertRaisesRegex(ValueError, "overlap"):
            hosts.plan(self.m)
        self.m["origin"]["cpus"] = [2, 3]
        self.assertEqual(hosts.plan(self.m)["connections"], 32)

    def test_join(self):
        local = json.loads((ROOT / "split.json").read_text())["rows"][2]
        metrics = local["metrics"]
        self.m["proxy"]["port"] = metrics["sockets"][0]["port"]
        plan = hosts.plan(self.m)
        zero = plan["start_ns"]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            file = out / "tickets.bin"
            file.write_bytes(gzip.decompress((ROOT / "split-03.bin.gz").read_bytes()))
            for i, role in enumerate(hosts.roles(self.m)):
                spec = self.m[role]
                dest = self.m[hosts.endpoint(self.m, role)]
                ident = {"role": role, "host": spec, "hz": 100}
                row = {"plan": plan, "identity": ident}
                hosts.write(out / f"{role}.plan.json", row)
                row.update(
                    complete=True,
                    elapsed_s=9,
                    exit=-15 if role == "origin" else 0,
                    first=snapshot(spec, zero, i * 10**14, 0),
                    last=snapshot(spec, zero, i * 10**14, 1),
                    baseline=[
                        {
                            "local": spec["ip"],
                            "peer": hosts.addr(dest),
                            "tcp_srtt_us": 35,
                            "http_ns": 75000,
                        }
                    ]
                    * 3,
                )
                if role == "origin":
                    row.update(
                        start_stats={
                            "calls": 200,
                            "h1": 200,
                            "connections": 32,
                            "accepted": 32,
                            "parity": {"x-forwarded-for": self.m["client"]["ip"]},
                        },
                        end_stats={
                            "calls": 200 + metrics["ok"],
                            "h1": 200 + metrics["ok"],
                            "connections": 33,
                            "accepted": 34,
                            "uri": "/api",
                            "method": "GET",
                        },
                    )
                if role == "client":
                    elapsed = metrics["duration_ns"] + metrics["drain_ns"]
                    row.update(
                        warmup=local["warmup"],
                        metrics=metrics,
                        done={"event": "done", "elapsed_ns": elapsed},
                        go=zero,
                        done_utc=zero + elapsed + 100000,
                        ledger_sha256=hosts.digest(file),
                    )
                hosts.write(out / f"{role}.json", row)
            result = hosts.merge(self.m, out)
            self.assertEqual(result["ok"], metrics["ok"])
            self.assertEqual(result["resources"]["proxy"]["matched_wait_ns"], 42)
            self.assertEqual(result["resources"]["client"]["snapshot_s"], 3.1)
            client = out / "client.json"
            original = client.read_bytes()
            for key, value in (
                ("go", zero + 20 * hosts.MS),
                ("baseline", []),
                ("ledger_sha256", "wrong"),
                ("complete", False),
            ):
                with self.subTest(field=key), self.assertRaises(ValueError):
                    client.write_text(json.dumps({**row, key: value}))
                    hosts.merge(self.m, out)
            client.write_bytes(original)
            self.m["origin"]["sha256"] = "e" * 64
            with self.assertRaisesRegex(ValueError, "mixed"):
                hosts.merge(self.m, out)


if __name__ == "__main__":
    unittest.main()
