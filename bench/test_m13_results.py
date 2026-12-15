"""Regressions against M13 raw evidence, including the stopped first stage."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from m13_audit import audit, audit_row, linked
from m13_report import report


ROOT = Path(__file__).parent/'results/m13'


class Recorded(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.smoke,cls.primary,cls.follow = [json.loads((ROOT/(n+'.json')).read_text())
                                          for n in ('smoke','primary','follow')]

    def test_actual_chain(self):
        self.assertFalse(linked(ROOT/'smoke.json')['complete'])
        for name in ('smoke','primary','follow'):
            expected = json.loads((ROOT/(name+'-summary.json')).read_text())
            self.assertEqual(report(ROOT/(name+'.json')),expected)

    def test_unrelated_failure_stops_selection(self):
        for change in [{'error':'wrong response'},{'pending':{}},{'tests':[]}]:
            with self.assertRaises(ValueError):
                audit(dict(self.smoke,**change))
        with self.assertRaises(ValueError):
            audit(dict(self.primary,rows=self.primary['rows'][1:]))

    def test_recovered_warmup(self):
        row = deepcopy(self.smoke['pending'])
        audit_row(row,self.smoke)
        row['prewarm'][0]['2xx'] += 1
        with self.assertRaises(ValueError):
            audit_row(row,self.smoke)

    def test_reuse_and_set_identity(self):
        row = deepcopy(self.primary['rows'][1])
        self.assertEqual(row['job']['variant'],'R1')
        for key in ('identity','final'):
            row['processes'][0][key]['sets'][0]['http_socket']['reuseport'] = False
        with self.assertRaises(ValueError):
            audit_row(row,self.primary)
        row = deepcopy(self.primary['rows'][1])
        peer = next(p for p in row['processes'][0]['diag']['sockets'] if p['count'])
        peer['index'] = 1-peer['index']
        with self.assertRaises(ValueError):
            audit_row(row,self.primary)

    def test_distribution_failures_not_eligible(self):
        self.assertIsNone(self.follow['decision']['recommendation'])
        row = deepcopy(next(r for r in self.follow['rows'] if r['metrics']['errors']))
        self.assertEqual(row['metrics']['http_503'],row['metrics']['errors'])
        row['metrics']['http_503'] = 0
        with self.assertRaises(ValueError):
            audit_row(row,self.follow)
