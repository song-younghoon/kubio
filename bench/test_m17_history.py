"""Offline checks of the M16 origin denominator and retained memory."""
import json
import unittest

from m17_history import ROOT, compare, history, rates, sample


class History(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = history()

    def test_m16_raw_and_normalized(self):
        wide = self.report['cases']['wide']
        delta = wide['median']['change_pct']
        self.assertAlmostEqual(delta['first_use'], 19.3427540356)
        self.assertAlmostEqual(delta['first_use_per_10k_ok'], 13.6171832202)
        self.assertAlmostEqual(delta['first_use_per_call'], delta['first_use_per_10k_ok'])
        self.assertEqual(wide['increased_above_aa'], [1, 2, 4])
        self.assertEqual(len(self.report['rows']), 24)

    def test_first_use_and_boundaries(self):
        first = self.report['rows'][0]
        self.assertGreater(first['warmup']['connections'], 0)
        self.assertEqual(first['first_use'], 0)
        self.assertEqual(first['boundaries']['common_local_ports'], 32)
        self.assertIsNone(first['pool_hits'])
        self.assertIsNone(first['accepts'])
        self.assertIsNone(self.report['cases']['closed']['median']['change_pct']['first_use'])
        self.assertIsNone(rates(0, 0, 0, 1)['first_use_per_10k_ok'])
        self.assertIsNone(rates(0, 0, 0, 1)['first_use_per_call'])

    def test_incomplete_and_retry(self):
        rows = [r for r in self.report['rows'] if r['case'] == 'wide']
        with self.assertRaises(ValueError):
            compare(rows[:-1])
        raw = json.loads((ROOT/'primary.json').read_text())['rows'][2]
        raw['upstream']['calls'] += 1
        with self.assertRaises(ValueError):
            sample(raw)
        raw['upstream']['calls'] -= 1
        del raw['upstream']['connections']
        with self.assertRaises(KeyError):
            sample(raw)

    def test_retention_baseline(self):
        old = self.report['retention']
        self.assertEqual(old['end_B_minus_A_kib']['Pss'], 692)
        self.assertEqual(old['growth_B_minus_A_kib']['Pss'], 590)
        self.assertEqual(old['B']['close_change_kib']['Pss'], -39)
        self.assertEqual(old['B']['points']['end']['origin_peers'], 0)


if __name__ == '__main__':
    unittest.main()
