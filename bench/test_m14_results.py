"""Exercise M14 validation failures on actual controlled and natural captures."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from m14_audit import audit_row, linked, trace
from m14_gate import validate
from m14_report import report, verify_denials

ROOT = Path(__file__).parent/'results/m14'


class Evidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.smoke = linked(ROOT/'smoke.json')
        cls.cause = linked(ROOT/'cause.json')
        cls.score = json.loads((ROOT/'score.json').read_text())

    def test_raw_summary(self):
        for phase in ('smoke','cause','score'):
            expected = json.loads((ROOT/(phase+'-summary.json')).read_text())
            self.assertEqual(report(ROOT/(phase+'.json')),expected)

    def test_no_129th_admission(self):
        gate = deepcopy(self.smoke['gate'])
        gate['trials']['G']['boundaries'][1]['response129'] = 200
        with self.assertRaises(ValueError):
            validate(gate)

    def test_wrong_counter(self):
        proc = self.cause['rows'][1]['processes'][0]
        original = proc['slots']
        for change in (dict(peak=129),dict(lost=1),dict(held=[0,1]),dict(waiters=1)):
            with self.assertRaises(ValueError):
                trace(dict(original,**change),proc)
        bad = deepcopy(original)
        bad['events'][0]['held'][0] -= 1
        bad['events'][0]['total'] -= 1
        with self.assertRaises(ValueError):
            trace(bad,proc)

    def test_wrong_sharing(self):
        row = deepcopy(next(r for r in self.score['rows'] if r['job']['variant']=='G'))
        row['processes'][0]['identity']['admission']['shared'] = False
        with self.assertRaises(ValueError):
            audit_row(row,self.score)

    def test_opposite_capacity(self):
        slots = deepcopy(self.cause['rows'][1]['processes'][0]['slots'])
        verify_denials(slots)
        event = slots['events'][0]
        event['held'][1-event['listener']] = 64
        event['total'] = 128
        with self.assertRaises(ValueError):
            verify_denials(slots)

    def test_unexpected_diagnostic(self):
        row = deepcopy(next(r for r in self.score['rows'] if r['job']['variant']=='A'))
        row['mid_slots'] = {}
        with self.assertRaises(ValueError):
            audit_row(row,self.score)
