"""Verify the recorded case boundaries and the diagnostic/score separation."""
from copy import deepcopy
from pathlib import Path
import unittest

from m18_report import check, counters, read, replay
from m18_samples import workers


ROOT = Path(__file__).resolve().parent/'results/m18'


class Capture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.diag = read(ROOT/'diag.json')
        cls.primary = read(ROOT/'primary.json')

    def test_worker_units(self):
        r = self.diag['rows'][0]
        w = workers(r,self.diag['meta']['layout'])
        self.assertAlmostEqual(w['wait_ms_10k'],w['w1_wait_ms_10k']+w['w2_wait_ms_10k'])
        for i in (1,2):
            self.assertAlmostEqual(w[f'w{i}_wait_pct']*r['metrics']['seconds']*10,w[f'w{i}_wait_ms'])

    def test_invalid_counter_in_correct_totals(self):
        r = deepcopy(self.diag['rows'][1])
        r['instances'][0]['after']['m18_yielded'] += 1
        r['profile']['yielded'] += 1
        with self.assertRaises(ValueError):
            counters(r)

    def test_score_must_exclude_probes_and_warmup(self):
        for field in ('extra','warm','incomplete','saturated'):
            with self.subTest(field=field), self.assertRaises(ValueError):
                r = deepcopy(self.primary['rows'][2])
                if field=='extra':
                    r['instances'][0]['after']['m18_lookup'] = 0
                elif field=='warm':
                    r['upstream']['connections'] += r['warmup_origin']['connections']
                elif field=='incomplete':
                    r['metrics']['verified_bytes'] -= 1
                else:
                    r['resources']['client'][0]['cpu_s'] = 16
                check(r,self.primary['meta'],'primary')

    def test_legacy_fixture_alias_does_not_replace_m17(self):
        smoke = read(ROOT/'smoke.json')
        exe = smoke['meta']['executable']
        self.assertNotEqual(exe['B'],exe['X'])
        self.assertEqual(smoke['drain']['B']['sha256'],exe['X']['sha256'])
        self.assertEqual(replay(ROOT/'smoke.json')['next'],['primary'])
