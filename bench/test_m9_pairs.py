"""Offline controls, pairing and trial provenance checks."""
import json
import unittest

from m9_pairs import FIELDS, pairs, read_controls, summary
from run import HERE

RESULTS = HERE / 'results/m9'


class Pairs(unittest.TestCase):
    def setUp(self):
        self.controls = read_controls(RESULTS/'controls.json')

    def test_noise(self):
        stats = summary(self.controls)
        for c in (1,32):
            report = stats[f'A/A c{c}']
            for field in FIELDS:
                values = [abs(r['B'][field] - r['A'][field])*100/r['A'][field] for r in report['repeats']]
                self.assertAlmostEqual(max(values), report['max_abs_pct'][field])
        self.assertEqual(round(stats['A/A c1']['repeats'][0]['A']['rps']), 16263)

    def test_invalid_controls(self):
        data = self.controls
        row = data['rows'][0]
        for obj, key, bad in ((data, 'complete', False), (row['job'], 'kind', 'A2'),
                              (row['metrics'], 'ok', 0), (row['metrics'], 'protocol', 'HTTP/2.0'),
                              (row['metrics']['client'], 'cgroup', row['metrics']['server']['cgroup']),
                              (row['backend_info'], 'cpus', [0,1]),
                              (data['meta']['executable']['kubio'], 'sha256', '0'*64)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                before, obj[key] = obj[key], bad
                summary(data)
            obj[key] = before

    def test_reversed_pair_and_ratio_of_medians(self):
        def sample(rep, side, rps, errors, missed):
            return dict(job=dict(repeat=rep, product=side),
                        metrics=dict(rps=rps, ok=rps*5, server_cpu_s=1, p99_ms=2, errors=errors, missed=missed))
        rows = [sample(0,'a',100,0,1), sample(0,'b',110,1,0),
                sample(1,'b',180,0,0), sample(1,'a',200,2,1)]
        data = pairs(rows, 'product', ('a','b'))
        ab, ba = data['repeats']
        self.assertAlmostEqual(ab['delta_pct']['rps'], 10)
        self.assertAlmostEqual(ba['delta_pct']['rps'], -10)
        self.assertAlmostEqual(ba['A']['cpu_us_per_ok'], 1000)
        self.assertEqual(ba['delta_count'], dict(errors=-2, missed=-1))
        self.assertAlmostEqual(data['medians']['delta_pct']['rps'], -100/30)

    def test_trial(self):
        for prefix in ('', 'timer-'):
            data = json.loads((RESULTS/(prefix+'trial.json')).read_text())
            result = summary(self.controls, data)
            self.assertEqual(result, json.loads((RESULTS/(prefix+'pairs.json')).read_text()))
            for case in data['cfg']['cases']:
                self.assertEqual(len(result['A/B '+case]['repeats']), 2)
        data['meta']['executable']['load']['sha256'] = '0'*64
        with self.assertRaisesRegex(ValueError, 'trial builds'):
            summary(self.controls, data)


if __name__ == '__main__':
    unittest.main()
