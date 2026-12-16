"""M35 split-host negative tests. Synthetic envelopes only, no sockets."""

import copy
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import m35_hosts as h
from m22_hosts import MS, NS, addr, digest, write
from m35_hosts_mix import kind
from m35_hosts_run import command, exit_code, targets
from test_m22_hosts import snapshot

FIX = h.HERE / "results/m22_5"


def service(role, n, zero):
    if role == "client":

        def records(a, b):
            return [
                [
                    i,
                    (i - a) * NS // n,
                    (i - a) * NS // n + 1,
                    (i - a) * NS // n + 2,
                    403 if kind(i) == "deny" else 200,
                    True,
                ]
                for i in range(a, b)
            ]

        return {
            "warmup": {"rows": records(0, n), "elapsed_ns": NS, "event": "ready"},
            "done": {"event": "done", "elapsed_ns": 3 * NS},
            "go": zero,
            "done_utc": zero + 3 * NS,
            "metrics": {
                "event": "result",
                "rows": records(n, 4 * n),
                "elapsed_ns": 3 * NS,
            },
            "sse": {"event": "sse", "ok": True},
        }
    if role == "proxy":
        return {}
    data = []
    for i in range(-1, 4 * n):
        if role == "auth" and kind(i) not in ("public", "static"):
            data.append(
                {
                    "i": i,
                    "status": 403 if kind(i) == "deny" else 204,
                    "valid": True,
                    "utc": zero + i * MS,
                }
            )
        if role == "origin" and kind(i) in ("sse", "post", "get"):
            data.append({"i": i, "origin": "A", "valid": True, "utc": zero + i * MS})
    if role == "origin":
        data.extend([{"probe": "A"}, {"probe": "B"}])
    return {"receipts": {"event": "receipts", "rows": data}}


def fixture(job, out, local):
    out.mkdir()
    hosts = job["roles"]
    zero = job["start_ns"]
    for i, (role, spec) in enumerate(hosts.items()):
        ident = {
            "role": role,
            "host": spec,
            "hz": 100,
            "binary": "/fixture",
            "sibling_groups": [[k] for k in spec["cpus"]],
        }
        row = {"plan": job, "identity": ident}
        write(out / f"{role}.plan.json", row)
        row.update(
            complete=True,
            elapsed_s=9,
            exit=exit_code(role, job["case"]),
            started_ns=zero - 5500 * MS,
            finished_ns=zero + 3500 * MS,
            first=snapshot(spec, zero, i * 10**14, 0),
            last=snapshot(spec, zero, i * 10**14, 1),
            live_sha256=spec["sha256"],
            argv=command(job, role, ident["binary"], None, out)[0],
        )
        if role in ("client", "proxy"):
            row["baseline"] = [
                {
                    "local": spec["ip"],
                    "peer": addr(d),
                    "tcp_srtt_us": 35,
                    "http_ns": None if job["case"] == "S" else 75000,
                }
                for d in targets(job, role)
                for _ in range(3)
            ]
        if job["case"] == "S":
            row.update(service(role, job["rate"], zero))
        else:
            m = local["metrics"]
            if role == "origin":
                row.update(
                    start_stats={
                        "calls": 200,
                        "h1": 200,
                        "connections": 32,
                        "closed": 4,
                        "unused": 3,
                        "accepted": 32,
                        "parity": {
                            "x-forwarded-for": hosts["client"]["ip"]
                            if "proxy" in hosts
                            else None
                        },
                    },
                    end_stats={
                        "calls": 200 + m["ok"],
                        "h1": 200 + m["ok"],
                        "connections": 33,
                        "accepted": 34,
                        "closed": 4,
                        "unused": 3,
                        "uri": "/api",
                        "method": "GET",
                    },
                )
            if role == "client":
                elapsed = m["duration_ns"] + m["drain_ns"]
                row.update(
                    warmup=copy.deepcopy(local["warmup"]),
                    metrics=copy.deepcopy(m),
                    go=zero,
                    done_utc=zero + elapsed + 10,
                    done={"event": "done", "elapsed_ns": elapsed},
                )
                for section in ["warmup", "metrics"]:
                    for lane in row[section]["lanes"] + row[section]["sockets"]:
                        lane["port"] = targets(job, role)[0]["port"]
                if job["case"] == "F":
                    ledger = out / "tickets.bin.gz"
                    ledger.write_bytes((FIX / local["ledger"]["name"]).read_bytes())
                    row["ledger_sha256"] = digest(ledger)
        write(out / f"{role}.json", row)


class TestHosts(unittest.TestCase):
    def setUp(self):
        self.m = h.read(h.EXAMPLE)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.out = Path(self.temp.name)

    @classmethod
    def setUpClass(cls):
        raw = h.read(FIX / "main.json")
        cls.samples = {r["job"]["case"]: r for r in raw["rows"]}

    def test_split_post_socket(self):
        with (
            patch("socket.create_connection") as connect,
            patch("ssl.SSLContext") as context,
        ):
            raw = connect.return_value
            raw.getsockname.return_value = (self.m["client"]["ip"], 1234)
            tls = context.return_value.wrap_socket.return_value
            tls.selected_alpn_protocol.return_value = "http/1.1"
            self.assertIs(h.mix.connect(self.m).sock, tls)
            raw.setsockopt.assert_called_once_with(
                socket.IPPROTO_TCP, socket.TCP_NODELAY, 1
            )

    def test_dry_offline(self):
        with (
            patch("socket.socket", side_effect=AssertionError),
            patch("subprocess.Popen", side_effect=AssertionError),
        ):
            plan = h.campaign(self.m)
            self.assertEqual(plan["elapsed_cap_s"], 1020)
            self.assertEqual(plan["topology"], "not-approved")
            self.assertEqual(plan["jobs"][1]["connections"], 128)
            self.assertEqual(plan["jobs"][1]["planned"], 0)
            h.export_jobs(plan, self.out / "config")
            with self.assertRaises(ValueError):
                h.attest(self.m, self.out)
            self.m.update(historical=True)
            jobs = h.campaign(self.m)["jobs"]
            self.assertEqual(len(jobs), 85)
            self.assertEqual(
                [j["arm"] for j in jobs if j["group"] == "compiler"][:9],
                list("RAXAXRXRA"),
            )

    def test_reject_bad_manifest(self):
        for field, value in [
            ("ip", "some.test"),
            ("ip", "127.0.0.1"),
            ("ip", "192.0.2.1"),
            ("boot_sha256", self.m["proxy"]["boot_sha256"]),
            ("port", 80),
            ("cpus", [0, 1, 2]),
        ]:
            m = copy.deepcopy(self.m)
            m["origin"][field] = value
            with self.assertRaises(ValueError):
                h.campaign(m)
        for key, bad in [
            ("approved", True),
            ("clock_uncertainty_ms", 2.1),
            ("service_rps", 12001),
            ("run", "local-practice"),
        ]:
            with self.assertRaises(ValueError):
                h.campaign(dict(self.m, **{key: bad}))
        with self.assertRaises(ValueError):
            h.campaign(self.m, True)

    def test_fake_separation(self):
        m = self.m
        m.update(approved=True, isolated=True, run="trial001")
        evidence = {
            "verified": True,
            "source": "synthetic",
            "run": m["run"],
            "boot": {k: m[k]["boot_sha256"] for k in h.ROLES},
        }
        hw = dict(evidence, physical={"origin": 1, "client": 2, "proxy": 3, "auth": 1})
        clock = dict(evidence, error_ms={r: 1 for r in h.ROLES})
        for name, item in [("hardware", hw), ("clock", clock)]:
            file = self.out / f"{name}.json"
            write(file, item)
            m[f"{name}_evidence_sha256"] = digest(file)
        h.attest(m, self.out)
        self.assertEqual(h.campaign(m)["topology"], "three-attested")
        hw["physical"]["proxy"] = 1
        path = self.out / "hardware.json"
        path.write_text(json.dumps(hw))
        m["hardware_evidence_sha256"] = digest(path)
        with self.assertRaisesRegex(ValueError, "same machine"):
            h.attest(m, self.out)
        m["proxy"].update(
            ip=m["origin"]["ip"], boot_sha256=m["origin"]["boot_sha256"], cpus=[3, 4]
        )
        self.assertEqual(h.campaign(m)["topology"], "partial-two-attested")

    def test_full_synthetic_campaign(self):
        with (
            patch("subprocess.Popen", side_effect=AssertionError),
            patch("socket.socket", side_effect=AssertionError),
        ):
            plan = h.campaign(self.m)
            for job in plan["jobs"]:
                fixture(job, self.out / job["id"], self.samples.get(job["case"]))
            result = h.verify(plan, self.out)
            self.assertEqual(result["topology"], "not-approved")
            self.assertEqual(len(result["windows"]), 34)
            self.assertEqual(result["windows"][-1]["expected_denied"], 15)
            self.assertEqual(result["windows"][1]["planned"], 0)
            (self.out / "duplicate").mkdir()
            with self.assertRaises(ValueError):
                h.verify(plan, self.out)

    def test_malformed_evidence(self):
        job = h.campaign(self.m)["jobs"][3]
        out = self.out / "test"
        fixture(job, out, self.samples["F"])
        self.assertEqual(h.merge(job, out)["costs"]["client"]["matched_wait_ns"], 42)
        client = out / "client.json"
        pristine = client.read_bytes()
        for k, v in [
            ("go", 0),
            ("complete", False),
            ("argv", []),
            ("live_sha256", "0" * 64),
            ("baseline", []),
        ]:
            client.write_text(json.dumps({**json.loads(pristine), k: v}))
            with self.assertRaises(ValueError):
                h.merge(job, out)
        client.unlink()
        with self.assertRaises(ValueError):
            h.merge(job, out)
        client.write_bytes(pristine)
        for edit in [
            {"topology": "three-attested"},
            {"arm": "X"},
            {"case": "W"},
            {"id": "another"},
        ]:
            with self.assertRaises(ValueError):
                h.merge(dict(job, **edit), out)
        with self.assertRaises(ValueError):
            h.unique([("plan", 1), ("plan", 2)])
        (out / "tickets.bin.gz").write_bytes(b"")
        with self.assertRaises(ValueError):
            h.merge(job, out)

    def test_repeated_post(self):
        job = h.campaign(self.m)["jobs"][-1]
        out = self.out / "test"
        fixture(job, out, None)
        origin = out / "origin.json"
        data = h.read(origin)
        data["receipts"]["rows"].append(data["receipts"]["rows"][1])
        origin.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            h.merge(job, out)


if __name__ == "__main__":
    unittest.main()
