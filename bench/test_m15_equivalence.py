"""Offline mutations of the M15 L1 captures. This suite opens no connections."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from m15_equivalence import validate


class Equivalence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).parent/'results/m15/smoke.json'
        cls.capture = json.loads(path.read_text())['equivalence']

    def test_recorded_pair(self):
        validate(self.capture)

    def test_unexpected_field_change_on_one_side(self):
        for endpoint in ('origin', 'client'):
            data = deepcopy(self.capture)
            data['B'][endpoint][0]['headers'].append(['X-Extra', 'value'])
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                validate(data)

    def test_same_error_on_both_sides(self):
        for endpoint, key in [('origin', 'x-real-ip'), ('origin', 'x-forwarded-for'),
                              ('origin', 'x-drop'), ('client', 'x-hop')]:
            data = deepcopy(self.capture)
            for arm in 'AB':
                data[arm][endpoint][0]['headers'].append([key, 'untrusted'])
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate(data)

    def test_reordered_duplicates(self):
        for endpoint, key in [('origin', 'x-trace'), ('client', 'set-cookie')]:
            data = deepcopy(self.capture)
            for arm in 'AB':
                headers = data[arm][endpoint][0]['headers']
                i, j = [i for i, (k, _) in enumerate(headers) if k.lower() == key]
                headers[i], headers[j] = headers[j], headers[i]
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate(data)

    def test_missing_or_wrong_exchange(self):
        for endpoint, index, key in [('origin', 2, 'target'), ('origin', 2, 'body_hex'),
                                     ('origin', 5, 'prefix_hex'), ('client', 5, 'prefix_hex'),
                                     ('client', 7, 'body_hex')]:
            data = deepcopy(self.capture)
            for arm in 'AB':
                data[arm][endpoint][index][key] = ''
            with self.subTest(endpoint=endpoint, key=key), self.assertRaises(ValueError):
                validate(data)
        data = deepcopy(self.capture)
        data['B']['peer_ports'][-1] += 1
        with self.assertRaises(ValueError):
            validate(data)
