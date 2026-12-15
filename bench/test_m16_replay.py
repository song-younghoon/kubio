"""Offline consistency checks for the adopted M16 bundle and archived trials."""
from copy import deepcopy
import csv
import json
from pathlib import Path
from statistics import median
import unittest

from m15_report import check_row
from m16 import LIMIT, config
import m16_drain
from m16_report import probe, replay, smoke
from m16_samples import samples

ROOT = Path(__file__).parent/'results/m16'


def read(name):
    return json.loads((ROOT/(name+'.json')).read_text())


class Capture(unittest.TestCase):
    def test_linked_capture_and_limits(self):
        self.assertEqual(sum(LIMIT.values()) - LIMIT['isolate'], 330)
        for phase in ('profile-a', 'profile-b', 'smoke', 'primary', 'follow'):
            self.assertLessEqual(config(phase)['estimate_s'], LIMIT[phase])
            actual = replay(ROOT/(phase+'.json'))
            self.assertEqual(actual, read(phase+'-summary'))
        self.assertTrue(actual['eligible_for_review'])

    def test_external_cpu_recalculation(self):
        rows = read('primary')['rows'][2:]
        for case, result in read('primary-summary')['performance']['cases'].items():
            changes, gaps = [], []
            for block in range(1, 5):
                controls = []
                candidate = []
                for r in rows:
                    j = r['job']
                    if (j['case'], j['block']) != (case, block):
                        continue
                    p, = r['resources']['servers']
                    target = controls if j['variant'] == 'A' else candidate
                    target.append((p['user_s']+p['system_s'])/r['metrics']['ok'])
                a1, a2 = controls
                b, = candidate
                changes.append(100*(2*b/(a1+a2)-1))
                gaps.append(200*abs(a2-a1)/(a1+a2))
            self.assertAlmostEqual(median(changes), result['median']['cpu'])
            self.assertAlmostEqual(median(gaps), result['aa']['cpu']['median'])
            self.assertEqual(sum(x < 0 for x in changes), result['improved']['cpu'])

    def test_csv_excludes_diagnostics_and_direct(self):
        rows = [r for phase in ('primary', 'follow') for r in samples(ROOT/(phase+'.json'))]
        self.assertEqual(len(rows), 36)
        with (ROOT/'samples.csv').open() as f:
            written = list(csv.DictReader(f))
        self.assertEqual(written, [{k:str(v) if v is not None else '' for k,v in row.items()}
                                   for row in rows])

    def test_reject_probe_mismatch(self):
        row = read('profile-a')['rows'][-1]
        n = row['warmup']['ok']+row['metrics']['ok']
        probe(row, n)
        with self.assertRaises(ValueError):
            probe(row, n+1)
        next(iter(row['profile'].values()))[2] += 1
        with self.assertRaises(ValueError):
            probe(row, n)

    def test_no_score_instrumentation_or_missing_streams(self):
        data = read('follow')
        for fault in ('preload', 'h2', 'cpu'):
            row = deepcopy(data['rows'][-1])
            if fault == 'preload':
                row['processes'][0]['preload'].append('LD_PRELOAD=counters.so')
            elif fault == 'h2':
                row['metrics']['sockets'][0]['peak'] -= 1
            else:
                row['cpu_us_per_ok'] *= .99
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                check_row(row, data['meta'])

    def test_admission_and_repeated_drain(self):
        binaries = {a:read('smoke')['meta']['executable'][a]['sha256'] for a in 'AB'}
        for name, rounds in [('drain', 4), ('retention', 24)]:
            evidence = read(name)
            self.assertEqual(evidence['plan'], read(name+'-plan'))
            self.assertEqual(evidence['plan']['binaries'], binaries)
            self.assertEqual(evidence['plan']['rounds'], rounds)
            self.assertTrue(m16_drain.validate(evidence))
            evidence['B']['rounds'][-1]['idle']['fds'] += 3
            with self.assertRaises(ValueError):
                m16_drain.validate(evidence)
        data = read('smoke')
        data['gate']['trials']['B']['sha256'] = binaries['A']
        with self.assertRaises(ValueError):
            smoke(data)


if __name__ == '__main__':
    unittest.main()
