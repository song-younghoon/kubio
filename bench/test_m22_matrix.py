"""No listeners or subprocesses. Cross-check the reference and scoring rules."""

import json
import unittest
from unittest.mock import patch

import m22_matrix as matrix


class MatrixTests(unittest.TestCase):
    def test_reference(self):
        rows = matrix.catalog()
        index = matrix.module_index(matrix.DATA, rows)
        matrix.static_index(matrix.DATA, rows, index)
        self.assertEqual(len(index), 136)
        self.assertEqual(len(matrix.DIRECTIVES), 41)
        self.assertEqual(len(matrix.probes()), 72)
        # A request matcher must not be mistaken for a method-changing rule.
        self.assertEqual(rows["M06"]["adapter_ids"], ["matcher.method"])
        self.assertEqual(rows["U06"]["adapter_ids"], ["directive.method"])
        self.assertEqual(rows["V02"]["adapter_ids"], ["response.header"])

    def test_wrong_balancer(self):
        rows = matrix.catalog()
        index = matrix.module_index(matrix.DATA, rows)
        raw = json.loads((matrix.DATA / "adapter.json").read_text())
        cases = raw["cases"]
        cases["lb_policy.cookie"]["adapted"] = cases["lb_policy.random"]["adapted"]
        with (
            patch.object(matrix.Path, "read_text", return_value=json.dumps(raw)),
            self.assertRaisesRegex(ValueError, "policy not adapted"),
        ):
            matrix.static_index(matrix.DATA, rows, index)

    def test_no_match_without_contract(self):
        row = {"id": "test", "policy": "=", "case_ids": []}
        with self.assertRaisesRegex(ValueError, "no measured evidence"):
            matrix.add_evidence({"test": row}, {})

    def test_missing_outcomes(self):
        for missing in ({}, {"demo": {"C": True, "B": True}}):
            row = {"id": "test", "policy": "=", "case_ids": ["demo"]}
            with self.assertRaises(ValueError):
                matrix.add_evidence({"test": row}, missing)

    def test_contract_overrides_pairwise_agreement(self):
        row = {"id": "test", "policy": "=", "case_ids": ["demo"]}
        cases = {"demo": {"C": False, "B": False, "X": False}}
        matrix.add_evidence({"test": row}, cases)
        self.assertEqual(row["before"], "부분 지원")
        self.assertEqual(row["after"], "부분 지원")

    def test_intended_difference_survives_pass(self):
        row = {"id": "test", "policy": "!", "case_ids": ["demo"]}
        cases = {"demo": {"C": True, "B": False, "X": True}}
        matrix.add_evidence({"test": row}, cases)
        self.assertEqual(row["before"], "부분 지원")
        self.assertEqual(row["after"], "의도된 차이")
