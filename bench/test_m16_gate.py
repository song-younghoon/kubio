"""Offline mutations of the uninstrumented L1 boundary ledger."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from m16_gate import validate


class GateReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).parent/'results/m16/smoke.json'
        cls.gate = json.loads(path.read_text())['gate']

    def test_observed(self):
        self.assertTrue(validate(self.gate))

    def test_direct_and_origin(self):
        for key in ('direct_held','direct_ok','attempts','origin_entries'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate(dict(self.gate, **{key:self.gate[key]-1}))

    def test_responses_and_shutdown(self):
        for key,value in [('response128',503),('response129',200),('fresh129',200),
                          ('finished',127),('fresh_finished',127),('control_removed',False),
                          ('exit_code',1)]:
            changed = deepcopy(self.gate)
            changed['trials']['A'][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate(changed)

    def test_lost_permit_or_wrong_rejection(self):
        for label,key in [('refused','rejected_total'),('refilled','healthy_targets'),
                          ('before_headers','aborted'),('during_body','2xx'),
                          ('drained','bytes_total'),('fresh128','active_requests'),
                          ('empty','connections'),('empty','active_requests')]:
            changed = deepcopy(self.gate)
            changed['trials']['B']['points'][label]['status'][key] += 1
            with self.subTest(label=label,key=key), self.assertRaises(ValueError):
                validate(changed)

    def test_missing_or_false_reacquisition(self):
        for label in ('before_headers_refill','during_body_refill','fresh128'):
            changed = deepcopy(self.gate)
            points = changed['trials']['A']['points']
            points[label]['entries'] -= 1
            with self.subTest(label=label), self.assertRaises(ValueError):
                validate(changed)
            del points[label]
            with self.subTest(label=label), self.assertRaises(ValueError):
                validate(changed)
