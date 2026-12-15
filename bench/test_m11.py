"""Offline affinity experiment regressions; use only actual archived L1 data."""
from copy import deepcopy
import json
import unittest

from m11_plan import config, plan, masks, strongest
from m11_report import audit
from run import HERE


class M11(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw=json.loads((HERE/'results/m11/smoke.json').read_text())

    def test_live_smoke(self):
        audit(self.raw)

    def test_missing_or_untrustworthy_window(self):
        for key in ('missing','scope','clock','thread','swap','percentile','counter','cleanup'):
            with self.subTest(key=key):
                raw = deepcopy(self.raw)
                b = raw['rows'][1]
                if key=='missing':
                    raw['rows'].pop()
                if key=='scope':
                    b['resources']['servers'][0]['cgroup']='wrong'
                if key=='clock':
                    b['window_ns']['elapsed']//=2
                if key=='thread':
                    b['resources']['servers'][0]['threads'].clear()
                if key=='swap':
                    b['instances'][0]['affinity']['tids'].reverse()
                if key=='percentile':
                    b['metrics']['p99_ms']*=1.1
                if key=='counter':
                    b['instances'][0]['runtime']['workers'][0]['tid']=-1
                if key=='cleanup':
                    raw['failure_probe']['reaped']=False
                with self.assertRaises(ValueError):
                    audit(raw)

    def test_design(self):
        rows=plan('primary')
        self.assertEqual(len(rows),24)
        for case in ('closed','rate'):
            seq=[j for j in rows if j['case']==case and not j['workers']]
            self.assertEqual(''.join(j['variant'] for j in seq),'AAABBABAAB')
            for order in ('AB','BA'):
                targets=[masks(j,[6,11]) for j in seq if j['variant']=='B' and j['order']==order]
                self.assertCountEqual(targets,[[[[6],[11]]],[[[11],[6]]]])
        blocks=plan('structure','AC')
        self.assertEqual(len(blocks),24)
        for i in range(4):
            self.assertEqual(set(j['variant'] for j in blocks[i:16:4]),set('ABCD'))
        self.assertEqual(''.join(j['variant'] for j in blocks[16:20]),'ACCA')
        for phase in ('smoke','primary','structure'):
            c=config(phase)
            self.assertLessEqual(c['estimate_s'],c['budget_s'])

    def test_fixed_rate_choice(self):
        rows=[dict(job=j,metrics=dict(rps={'A':95,'B':94,'C':112,'D':100}[j['variant']],p99_ms=1),
                   cpu_us_per_ok=2) for j in plan('structure')[:16]]
        self.assertEqual(strongest(rows),'AC')
        with self.assertRaises(ValueError):
            strongest(rows[:-1])
