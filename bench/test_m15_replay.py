"""Offline checks of instrument separation, mechanism and measured denominators."""
from copy import deepcopy
import json
from pathlib import Path
from statistics import median
import unittest

from m15 import LIMIT, config
from m15_report import check_row, clock, pc_summary, replay
from m15_samples import samples


ROOT = Path(__file__).parent/'results/m15'


def read(name):
    return json.loads((ROOT/(name+'.json')).read_text())


class Replay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.primary = read('primary')
        cls.raw = read('profile-a')
        cls.candidate = read('profile-b')

    def test_predecessors_and_budgets(self):
        self.assertEqual(sum(LIMIT.values()),330)
        for phase,limit in LIMIT.items():
            self.assertLessEqual(config(phase)['estimate_s'],limit)
        for phase in ('profile-a','profile-b','smoke','primary'):
            stored = read(phase+'-summary')
            self.assertEqual(json.loads(json.dumps(replay(ROOT/(phase+'.json')))),stored)
        self.assertFalse(stored['advance'])
        self.assertFalse(stored['adopt'])

    def test_clock_and_formatter_counts(self):
        row = deepcopy(self.candidate['rows'][-2])
        self.assertEqual(clock(row)['peer_value']['calls'],32)
        log = next(iter(row['profile'].values()))
        log['peer_value']['calls'] += 1
        with self.assertRaises(ValueError):
            clock(row)

    def test_pc_loss(self):
        row = deepcopy(self.raw['rows'][0])
        row['profile']['bins'].pop()
        with self.assertRaises(ValueError):
            pc_summary(row)

    def test_reject_wrong_cost_or_scope(self):
        for key in ('cpu','preload','binary','reuse','body','throttle','histogram','limit'):
            row = deepcopy(self.primary['rows'][2])
            p, = row['processes']
            match key:
                case 'cpu':
                    row['cpu_us_per_ok'] *= 0.99
                case 'preload':
                    p['preload'].append('LD_PRELOAD=counters.so')
                case 'binary':
                    p['sha256'] = self.primary['meta']['executable']['B']['sha256']
                case 'reuse':
                    row['metrics']['reused'] -= 1
                case 'body':
                    row['upstream']['calls'] += 1
                case 'throttle':
                    row['throttle_after'][0]['nr_throttled'] += 1
                case 'histogram':
                    row['metrics']['p99_ms'] = row['metrics']['p50_ms']
                case 'limit':
                    row['instances'][0]['config'] += 'max_in_flight = 256'
            with self.subTest(key=key), self.assertRaises(ValueError):
                check_row(row,self.primary['meta'])

    def test_independent_primary_cost(self):
        # Recompute just the CPU decision without the controller's derived CPU field.
        rows = self.primary['rows'][2:]
        self.assertEqual(len(rows),24)
        self.assertEqual(len(list(samples(ROOT/'primary.json'))),24)
        for case in ('closed','wide'):
            changes, gaps = [], []
            for block in range(1,5):
                costs = {'A':[],'B':[]}
                for r in rows:
                    j = r['job']
                    if j['case']==case and j['block']==block:
                        p, = r['resources']['servers']
                        costs[j['variant']].append((p['user_s']+p['system_s'])/r['metrics']['ok'])
                a1,a2 = costs['A']
                b, = costs['B']
                changes.append(100*(2*b/(a1+a2)-1))
                gaps.append(200*abs(a2-a1)/(a1+a2))
            expected = read('primary-summary')['performance']['cases'][case]
            self.assertAlmostEqual(median(changes),expected['median']['cpu'])
            self.assertAlmostEqual(median(gaps),expected['aa']['cpu']['median'])
            self.assertEqual(sum(x<0 for x in changes),expected['improved']['cpu'])


if __name__=='__main__':
    unittest.main()
