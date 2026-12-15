"""Offline regression tests for the M10 decision and raw run audit."""
import copy
import json
import unittest

from m10 import plan
from m10_report import audit, audit_row, compare, history, summarize
from run import HERE


class Placement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = HERE/'results/m10'
        cls.primary = cls.load('primary')

    @classmethod
    def load(cls, stem):
        return json.loads((cls.folder/(stem+'.json')).read_text())

    def test_reference_files(self):
        for name in ('primary','pool','h2'):
            data = self.load(name)
            self.assertEqual(summarize(data), self.load(name+'-summary'))
            self.assertEqual(len(data['rows']), len(plan(name)))
        audit(self.load('smoke-checked'))

    def test_default_comparison(self):
        report = history(HERE/'results/m9/standard.json', self.folder/'standard.json')
        self.assertEqual(report, self.load('comparison'))
        self.assertNotIn('production', report['changed_hashes'])
        for run in ('m9','m10'):
            self.assertEqual(len(report[run]['groups']), 17)
            self.assertEqual(report[run]['cfg']['rate'], 12000)
            self.assertEqual(len(report[run]['groups']['rate/kubio']['repeats']), 3)

    def test_reject_bad_denominators_and_limits(self):
        d = self.primary
        for key in ('elapsed', 'cpu', 'placement', 'idle', 'merge', 'target', 'window', 'tls'):
            with self.subTest(key=key):
                r = copy.deepcopy(d['rows'][5])
                self.assertEqual(r['job']['variant'], 'B')
                if key=='elapsed':
                    r['window_ns']['elapsed'] *= 2
                if key=='cpu':
                    r['cpu_us_per_ok'] /= 2
                if key=='placement':
                    r['instances'][1]['process']['cpus'] = [0]
                if key=='idle':
                    from run import sha
                    s = r['instances'][0]
                    s['config'] = s['config'].replace('max_idle = 16','max_idle = 32')
                    s['sha256'] = sha(s['config'].encode())
                if key=='merge':
                    # With coarse buckets two lane percentiles can coincide.
                    r = copy.deepcopy(next(row for row in d['rows']
                        if row['metrics']['p99_ms'] != sum(l['p99_ms'] for l in row['metrics']['lanes'])/2))
                    m = r['metrics']
                    m['p99_ms'] = sum(l['p99_ms'] for l in m['lanes'])/2
                if key=='target':
                    r['targets'][1]=r['targets'][0]
                if key=='window':
                    r['resources']['servers'][1]['begin_ns'] += 1_000_000_000
                if key=='tls':
                    r['instances'][0]['secure']['h2']['alpn']='http/1.1'
                with self.assertRaises(ValueError):
                    audit_row(r,d['cfg'],d['origin']['addr'])

    def test_direction_and_per_metric_noise(self):
        d = compare(self.primary)
        for case in ('closed','rate'):
            rows = [r for r in self.primary['rows'] if r['job']['case']==case and not r['job']['workers']]
            for pair,left,right in [('AA',0,1),('AB',2,3),('BA',5,4)]:
                delta=d['cases'][case][pair]['delta_pct']
                for key,raw in [('rps','rps'),('p99','p99_ms')]:
                    self.assertAlmostEqual(delta[key],100*(rows[right]['metrics'][raw]/rows[left]['metrics'][raw]-1))
        self.assertTrue(d['throughput_gate'])
        self.assertEqual(d['repeated_rate_regressions'],[])
        self.assertFalse(compare(self.load('pool'))['throughput_gate'])

    def test_unfinished_order_and_h2_ownership(self):
        d = self.load('h2')
        d['complete']=False
        with self.assertRaises(ValueError):
            audit(d)
        d['complete']=True
        row=d['rows'][1]
        row['nginx_workers'].clear()
        with self.assertRaises(ValueError):
            audit(d)
        d['rows'].reverse()
        with self.assertRaises(ValueError):
            audit(d)
