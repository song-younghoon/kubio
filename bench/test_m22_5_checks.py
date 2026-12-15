"""Offline controls. No child process, cargo or socket startup."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import m22_5_checks as suite


class Recheck(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.dest = Path(scratch.name)
        self.cmds = suite.commands("L1", self.dest, self.dest, {})
        self.seal = self.dest / "L1.dry"
        inputs = patch.object(suite, "sources", return_value={"Cargo.lock": "before"})
        inputs.start()
        self.addCleanup(inputs.stop)
        suite.save(
            self.seal,
            {
                "level": "L1",
                "cap_s": 30,
                "dry_s": 0.4,
                "work": str(self.dest),
                "output": str(self.dest),
                "seals": {},
                "paths": {},
                "sources": suite.sources(),
                "binaries": {},
                "commands": self.cmds,
            },
        )
        batches = []
        for k in self.cmds:
            log = self.dest / f"{k}.log"
            log.write_text("ok")
            batches.append(
                {"elapsed_s": 0.2, "codes": {k: 0}, "logs": {k: suite.digest(log)}}
            )
        self.record = {
            "plan_sha256": suite.digest(self.seal),
            "elapsed_s": 3,
            "batches": batches,
        }

    def replay(self):
        suite.save(self.dest / "L1.elapsed", self.record)
        return suite.verify_run(self.dest, "L1")

    def test_exact_budget_is_valid(self):
        self.record["elapsed_s"] = 30
        self.assertEqual(self.replay(), ({}, 30))

    def test_dry_run_is_charged(self):
        self.record["elapsed_s"] = 2
        with self.assertRaisesRegex(ValueError, "suite budget"):
            self.replay()

    def test_failed_child(self):
        self.record["batches"][0]["codes"]["cargo-X"] = 1
        with self.assertRaisesRegex(ValueError, "test failure"):
            self.replay()

    def test_missing_feature_matrix(self):
        self.record["batches"].pop(1)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.replay()

    def test_drift(self):
        (self.dest / "core.log").write_text("changed")
        with self.assertRaisesRegex(ValueError, "log mismatch"):
            self.replay()

    def test_variants_are_distinct(self):
        default, lean = self.cmds["cargo-X"], self.cmds["cargo-lean"]
        self.assertNotIn("--no-default-features", default)
        self.assertIn("--no-default-features", lean)
        self.assertNotEqual(
            default[default.index("--target-dir") + 1],
            lean[lean.index("--target-dir") + 1],
        )

        origin = self.cmds["cargo-origin"]
        self.assertEqual(
            origin[origin.index("--manifest-path") + 1], "bench/rust-origin/Cargo.toml"
        )
        self.assertEqual(origin[-1], str(self.dest / "target-origin"))

    def test_contract_equality_ignores_only_new_hash(self):
        plan = suite.read(suite.BASE / "sites.plan.json")
        plan["sha256"]["X"] = "candidate"
        plan["cases"].remove("spa.api404")
        suite.save(self.dest / "sites.plan.json", plan)
        with self.assertRaisesRegex(ValueError, "changed M22 contract"):
            suite.contract_plan(self.dest, "sites", plan["sha256"])

    def test_only_acme_shares_a_batch(self):
        cmds = suite.commands(
            "compat",
            self.dest,
            self.dest,
            {"X": "candidate", "B": "prior", "C": "caddy"},
        )
        self.assertEqual(
            [group for group in suite.batches(cmds) if len(group) > 1],
            [list(suite.CHALLENGES)],
        )


if __name__ == "__main__":
    unittest.main()
