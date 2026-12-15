"""Offline tests. No server processes or load required."""
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import unittest

from m12_audit import audit, audit_row
from m12_plan import BLOCKS, change, config, decision, effects, plan
from m12_report import linked, summary


def synthetic():
    def row(j):
        fast = j['variant'] in 'RC'
        return dict(job=j,metrics=dict(rps=110 if fast else 100,p99_ms=1),
                    cores=1.045 if fast else 1,cpu_us_per_ok=9500 if fast else 10000)
    return [row(j) for j in plan('primary')]


class Plan(unittest.TestCase):
    def test_balanced(self):
        for column in zip(*BLOCKS):
            self.assertEqual(set(column),set('ASRC'))
        self.assertEqual(Counter(b[i:i+2] for b in BLOCKS for i in range(3)),
                         Counter(a+b for a in 'ASRC' for b in 'ASRC' if a!=b))
        for p,b in [('smoke',None),('primary',None)]+[('follow',x) for x in ('R','S','C','noise')]:
            cfg = config(p,b)
            self.assertLessEqual(cfg['estimate_s'],cfg['budget_s'])
            self.assertEqual(cfg['estimate_s'],len(plan(p,b))*(cfg['duration']+2)+cfg['reserve_s'])

    def test_branches_and_noise_floor(self):
        rows = synthetic()
        self.assertEqual(decision(rows)['branch'],'R')
        rows[2]['metrics']['rps'] = 115
        self.assertEqual(decision(rows)['branch'],'noise')
        for variant,expected in [('S','S'),('R','C')]:
            rows = synthetic()
            for r in rows:
                if r['job']['variant']==variant:
                    r['metrics']['rps'] = 110
                    r['cpu_us_per_ok'] = 9500 if variant=='S' else 10001
            self.assertEqual(decision(rows)['branch'],expected)

    def test_paired_not_ratio_of_medians(self):
        rows = synthetic()
        for r in rows:
            j = r['job']
            if j['group']=='block' and j['variant']=='S':
                r['metrics']['rps'] = 10*j['block']
        self.assertAlmostEqual(effects(rows)['RS'][1]['rps'],450)
        with self.assertRaises(ValueError):
            effects(rows[:8])

    def test_decomposition(self):
        rows = synthetic()
        d = change(rows[5],rows[8])
        self.assertAlmostEqual((1+d['cores']/100)*(1+d['efficiency']/100),1+d['rps']/100)

    def test_follow_rate_and_h2(self):
        for v in 'RS':
            jobs = plan('follow',v)
            for case,count in [('rate',8),('tls',4),('h2',4)]:
                group = [j for j in jobs if j['case']==case and j['group']=='pair']
                self.assertEqual(len(group),count)
                self.assertEqual(Counter(j['variant'] for j in group[::2]),{'A':count//4,v:count//4})


class Evidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads((Path(__file__).parent/'results/m12/smoke.json').read_text())

    def test_reference(self):
        self.assertEqual(len(summary(self.data)['windows']),4)

    def test_preserved_chain(self):
        root = Path(__file__).parent/'results/m12'
        for phase in ('smoke','primary','follow'):
            result = summary(linked(root/(phase+'.json')))
            self.assertEqual(result,json.loads((root/(phase+'-summary.json')).read_text()))
            for changes in result.get('paired',{}).values():
                for d in changes:
                    self.assertAlmostEqual((1+d['cores']/100)*(1+d['efficiency']/100),1+d['rps']/100)

    def test_placement(self):
        data = deepcopy(self.data)
        data['meta']['layout']['origin'] = data['meta']['layout']['product']
        with self.assertRaises(ValueError):
            audit(data)

    def test_incomplete(self):
        with self.assertRaises(ValueError):
            audit(dict(self.data,rows=self.data['rows'][:-1]))

    def check_bad(self,index,mutate):
        row = deepcopy(self.data['rows'][index])
        mutate(row)
        with self.assertRaises(ValueError):
            audit_row(row,self.data)

    def test_runtime_and_pool(self):
        self.check_bad(2,lambda r:r['processes'][0]['identity']['runtimes'].pop())
        self.check_bad(2,lambda r:r['processes'][0]['diag']['pools'][0].update(cross_runtime=1))
        self.check_bad(1,lambda r:r['processes'][0]['diag']['pools'].pop())
        self.check_bad(1,lambda r:next(s for s in r['processes'][0]['diag']['sockets']
                                     if s['count']).update(upstream_ports={}))

    def test_traffic(self):
        self.check_bad(2,lambda r:r['targets'].reverse())
        self.check_bad(2,lambda r:r['metrics'].update(alpn='http/1.1'))
        self.check_bad(2,lambda r:r['metrics']['sockets'][0].update(concurrency=16))
        self.check_bad(1,lambda r:r['instances'][0]['after'].update(requests_total=0))
        self.check_bad(3,lambda r:r['metrics'].update(planned=6000))
        self.check_bad(3,lambda r:r['metrics'].update(p99_ms=99))
        self.check_bad(3,lambda r:r['metrics']['histogram'].popitem())

    def test_process_accounting(self):
        self.check_bad(3,lambda r:r['resources']['servers'].pop())
        self.check_bad(3,lambda r:r.update(cores=1))
        self.check_bad(0,lambda r:r['resources']['servers'][0]['threads'][0].update(affinity_before=[0]))
        self.check_bad(2,lambda r:r['resources']['peak']['servers'].update(memory_kib=262145))
