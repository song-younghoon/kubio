"""Preflight the live traffic schema against preserved M13 samples."""
import json
from pathlib import Path
import unittest

from m14 import config
from m14_audit import prior_schema, traffic


class Audit(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).parent/'results/m13/follow.json'
        self.row = json.loads(path.read_text())['rows'][5]

    def test_original_503(self):
        self.assertEqual(prior_schema()['errors'],1077)
        self.assertEqual(self.row['metrics']['http_503'],85)
        traffic(self.row,5)

    def test_no_missing_zero(self):
        del self.row['prewarm']
        with self.assertRaises(KeyError):
            traffic(self.row,5)

    def test_failed_accounting(self):
        self.row['metrics']['http_503'] -= 1
        with self.assertRaises(ValueError):
            traffic(self.row,5)

    def test_budgets(self):
        for p,limit,size in [('smoke',30,0),('cause',120,9),('score',180,26)]:
            cfg = config(p)
            self.assertEqual((cfg['budget_s'],len(cfg['jobs'])),(limit,size))
            self.assertLessEqual(cfg['estimate_s'],limit)
