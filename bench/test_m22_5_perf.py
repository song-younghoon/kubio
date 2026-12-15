"""Offline checks for the M22.5 campaign. No process launch or benchmark."""

import copy
import json
import unittest

from m20 import HERE
from m22_5_perf import BASE_SHA, ORIGIN, SCHEMA, check_reference, plan, reference
from m22_5_report import comparison, samples, verify_plan


class Campaign(unittest.TestCase):
    def test_main_order_and_timing(self):
        cfg = plan("main")
        self.assertEqual(cfg["budget"], 150)
        self.assertLessEqual(cfg["estimate_s"], cfg["budget"])
        self.assertEqual(len(cfg["jobs"]) * (cfg["warmup"] + cfg["duration"]), 96)
        for case in "HWF":
            jobs = [j for j in cfg["jobs"] if j["case"] == case]
            self.assertEqual("".join(j["arm"] for j in jobs), "AXXAXAAX")
            self.assertTrue(all(j["ledger"] == (case == "F") for j in jobs))

    def test_diagnostics_share_one_budget(self):
        for cases in ("H", "HF", "WH", "FW"):
            cfg = plan("aux", cases)
            self.assertEqual(cfg["budget"], 60)
            self.assertLessEqual(cfg["estimate_s"], cfg["budget"])
            self.assertEqual(
                "".join(j["arm"] for j in cfg["jobs"]), "ARXXRA" * len(cases)
            )
        for stage, cases in (
            ("aux", "HH"),
            ("aux", "HWF"),
            ("main", "H"),
            ("aux", "M"),
        ):
            with self.assertRaises(ValueError):
                plan(stage, cases)

    def test_required_checkpoints(self):
        cfg = plan("main")
        seal = {"schema": SCHEMA, "cfg": cfg, "meta": {}}
        raw = {
            **seal,
            "complete": True,
            "elapsed_s": 100,
            "rows": [{"job": j} for j in cfg["jobs"]],
        }
        verify_plan(raw, seal, 101)
        for extra in (
            {"interrupted": ""},
            {"complete": False},
            {"rows": raw["rows"][1:]},
        ):
            with self.assertRaises(ValueError):
                verify_plan({**raw, **extra}, seal, 101)
        for wall in (96, 150.01):
            with self.assertRaises(ValueError):
                verify_plan(raw, seal, wall)

    def test_frozen_m22_profile(self):
        inputs, meta = reference()
        meta["origin_base"] = {k: inputs[k] for k in ORIGIN}
        meta["base_sha"] = BASE_SHA
        check_reference(meta)
        for change in ("origin", "driver", "profile"):
            altered = copy.deepcopy(meta)
            if change == "origin":
                altered["origin_base"]["Cargo.lock"] = ""
            elif change == "driver":
                altered["env"]["inputs"]["m22load.patch"] = ""
            else:
                altered["templates"]["X"]["kubio.toml"] += "\n"
            with self.assertRaises(ValueError):
                check_reference(altered)

    def test_replay_of_existing_fixed_ledger(self):
        # Only exercise the shared raw reader. These are M22 B and X samples.
        path = HERE / "results/m22/final.json"
        raw = json.loads(path.read_bytes())
        raw["rows"] = raw["rows"][:2]
        rows = samples(raw, path)
        self.assertEqual(len(rows), 2)
        for r in rows:
            self.assertEqual(r["planned"], 36000)
            self.assertEqual(r["top"]["n"], (r["ok"] + 99) // 100)
            self.assertEqual(r["late"]["n"], sum(r["late"]["over10"].values()))
        raw["rows"][0]["metrics"]["missed"] += 1
        with self.assertRaises(ValueError):
            samples(raw, path)

    def test_per_pair_gates_not_median_gates(self):
        stats = dict.fromkeys(
            (
                "server_cores",
                "origin_cores",
                "client_cores",
                "server_wait_ms",
                "origin_wait_ms",
                "client_wait_ms",
                "host_sibling_busy",
                "planned",
                "started",
                "errors",
                "missed",
                "timeouts",
                "bad_status",
                "transport_errors",
                "invalid_response",
                "http_503",
                "new",
                "unused",
                "new_per_10k",
            ),
            0,
        )
        base = dict(
            stats,
            case="F",
            rps=100,
            cpu=100,
            p99=1,
            fds=10,
            pss=1000,
            ok=100,
            launch_p99=0.2,
            service_p99=0.9,
            top={"n": 0, "over10": {}},
            late={"n": 0, "over10": {}},
            slo=True,
        )
        rows = [dict(base, block=i, arm="A") for i in range(1, 5)]
        rows.extend(
            dict(base, block=i, arm="X", cpu=106, rps=94, p99=2.1) for i in range(1, 5)
        )
        rows[-1].update(cpu=105, rps=95, p99=2)
        rows[-2].update(p99=2)
        self.assertTrue(all(comparison(rows, "AX", True)["alerts"].values()))
        rows[-2].update(cpu=105, rps=95)
        rows[-3].update(p99=2)
        self.assertFalse(any(comparison(rows, "AX", True)["alerts"].values()))
        aux = [r for r in rows if r["block"] <= 2]
        self.assertNotIn("alerts", comparison(aux, "AX", False))


if __name__ == "__main__":
    unittest.main()
