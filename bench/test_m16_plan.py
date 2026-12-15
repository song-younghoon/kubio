"""Offline gate checks on synthetic windows and a previous raw capture."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from m16_plan import RULES, evaluate, plan
from test_m15_plan import arm, fixture


def isolation(case):
    template = arm(fixture(), case, 'A')[0]
    rows = []
    for i, j in enumerate(plan('isolate', case)):
        r = deepcopy(template)
        r.update(job=j, window_ns=dict(sent=3*i+1, received=3*i+2),
                 cpu_us_per_ok={'A': 100, 'B': 110, 'C': 99}[j['variant']])
        r['metrics']['rps'] = {'A': 100, 'B': 80, 'C': 120}[j['variant']]
        rows.append(r)
    return rows


class Plan(unittest.TestCase):
    def test_schedule(self):
        json.dumps(RULES, allow_nan=False)
        primary = plan('primary')
        self.assertEqual(''.join(j['variant'] for j in primary), 'AAB'*2+'BAA'*4+'AAB'*2)
        self.assertEqual([j['case'] for j in primary],
                         [c for c in ('closed', 'wide', 'wide', 'closed')*2 for _ in range(3)])
        self.assertEqual([j['block'] for j in primary], [i for i in range(1, 5) for _ in range(6)])
        follow = plan('follow')
        self.assertEqual([j['case'] for j in follow], ['rate']*4+['h2x1']*4+['h2x4']*4)
        self.assertEqual(''.join(j['variant'] for j in follow), 'ABBA'*3)
        for case in ('closed', 'wide'):
            jobs = plan('isolate', case)
            self.assertEqual(''.join(j['variant'] for j in jobs), 'ABCCBA'*2)
            self.assertTrue(all(j['case'] == case and j['group'] == 'isolate' for j in jobs))
        for args in [('isolate', None), ('isolate', 'rate'), ('primary', 'wide'), ('standard', None)]:
            with self.assertRaises(ValueError):
                plan(*args)

    def test_prior_raw_format(self):
        path = Path(__file__).parent/'results/m15/primary.json'
        rows = [r for r in json.loads(path.read_text())['rows'] if r['job']['group'] == 'primary']
        verdict = evaluate(rows, 'primary')
        self.assertTrue(verdict['valid'], verdict.get('error'))
        self.assertFalse(verdict['passed'])
        self.assertEqual(verdict['isolate_case'], 'closed')
        self.assertAlmostEqual(verdict['cases']['closed']['median']['cpu'], 3.4628774387)
        json.dumps(verdict, allow_nan=False)

    def test_alternative_qualifiers_and_joint_challenge(self):
        for cpu, rps, cpu_pass, rps_pass, challenge in (
                (95, 105, False, False, False),
                (94.99, 105, True, False, False),
                (95, 105.01, False, True, False),
                (91, 110, True, True, False),
                (90, 109, True, True, False),
                (90, 110, True, True, True)):
            rows = fixture()
            for b in arm(rows):
                b['cpu_us_per_ok'] = cpu
                b['metrics']['rps'] = rps
            verdict = evaluate(rows, 'primary')
            self.assertEqual(verdict['cpu_gain'], cpu_pass)
            self.assertEqual(verdict['throughput_gain'], rps_pass)
            self.assertEqual(verdict['challenge'], challenge)
            self.assertEqual(verdict['passed'], cpu_pass or rps_pass)
            self.assertEqual(verdict['isolate_case'], None if cpu_pass or rps_pass else 'closed')

    def test_each_metric_requires_three_wins(self):
        rows = fixture()
        for i, b in enumerate(arm(rows)):
            b['cpu_us_per_ok'] = 87 if i < 2 else 100
            b['metrics']['rps'] = 100 if i < 2 else 113
        self.assertFalse(evaluate(rows, 'primary')['passed'])
        arm(rows)[2]['cpu_us_per_ok'] = 99
        self.assertTrue(evaluate(rows, 'primary')['passed'])

    def test_thresholds_from_same_metric(self):
        rows = fixture()
        for i, a in enumerate(arm(rows, variant='A')):
            a['cpu_us_per_ok'] = 96 if i % 2 == 0 else 104
            a['metrics']['rps'] = 95 if i % 2 == 0 else 105
        for b in arm(rows):
            b['cpu_us_per_ok'] = 92
            b['metrics']['rps'] = 110
        result = evaluate(rows, 'primary')
        self.assertFalse(result['passed'])
        gains = result['cases']['closed']['gains']
        self.assertEqual(gains['cpu']['threshold'], 8)
        self.assertEqual(gains['rps']['threshold'], 10)
        for b in arm(rows):
            b['cpu_us_per_ok'] = 91.99
        self.assertTrue(evaluate(rows, 'primary')['passed'])

    def test_direction_under_each_control(self):
        for slot in (-1, -2):
            rows = fixture()
            for b, cpu, rps in zip(arm(rows), (90, 90, 112, 99), (110, 110, 88, 101)):
                b['cpu_us_per_ok'] = cpu
                b['metrics']['rps'] = rps
            a = arm(rows, variant='A')
            a[slot]['cpu_us_per_ok'], a[-3-slot]['cpu_us_per_ok'] = 80, 120
            a[slot]['metrics']['rps'], a[-3-slot]['metrics']['rps'] = 120, 80
            v = evaluate(rows, 'primary')
            self.assertFalse(v['passed'])
            for gain in v['cases']['closed']['gains'].values():
                self.assertEqual(gain['gain'], 5.5)
                self.assertFalse(gain['sensitivity_ok'])

    def test_width_selection_and_guards(self):
        rows = fixture()
        for b in arm(rows):
            b['cpu_us_per_ok'] = 90
            b['metrics']['rps'] = 97
        for b in arm(rows, 'wide')[:3]:
            b['cpu_us_per_ok'] = 103
        self.assertTrue(evaluate(rows, 'primary')['passed'])
        arm(rows, 'wide')[-1]['cpu_us_per_ok'] = 100.01
        verdict = evaluate(rows, 'primary')
        self.assertEqual(verdict['reasons'], ['wide_cpu_all'])
        self.assertEqual(verdict['isolate_case'], 'wide')
        for b in arm(rows):
            b['metrics']['rps'] = 94
        self.assertEqual(evaluate(rows, 'primary')['isolate_case'], 'closed')
        for b in arm(rows, 'wide')[:3]:
            b['cpu_us_per_ok'] = 107
        verdict = evaluate(rows, 'primary')
        self.assertIn('wide_cpu_increase', verdict['reasons'])
        self.assertIn('closed_rps_loss', verdict['reasons'])
        self.assertEqual(verdict['isolate_case'], 'wide')

    def test_tail_and_resource_review(self):
        rows = fixture()
        for b in arm(rows):
            b['cpu_us_per_ok'] = 90
        for b in arm(rows, 'wide')[:2]:
            b['resources']['peak']['servers'].update(pss_kib=5001, fds=101)
            b['metrics']['p99_ms'] = 2
        arm(rows, 'wide')[0]['metrics']['p99_ms'] = 2.1
        verdict = evaluate(rows, 'primary')
        self.assertTrue(verdict['passed'])
        self.assertEqual([r['metric'] for r in verdict['resource_review']], ['pss_kib', 'fds'])
        arm(rows, 'wide')[1]['metrics']['p99_ms'] = 2.01
        verdict = evaluate(rows, 'primary')
        self.assertEqual(verdict['isolate_case'], 'wide')
        self.assertEqual(verdict['reasons'], ['wide_p99'])

    def test_follow_guards(self):
        rows = fixture('follow')
        for b in arm(rows, 'h2x1'):
            b['metrics']['rps'] = 95
        for b in arm(rows, 'h2x4'):
            b['metrics']['p99_ms'] = 2
        for b in arm(rows, 'rate'):
            b['cpu_us_per_ok'] = 105
        self.assertTrue(evaluate(rows, 'follow')['passed'])
        for b in arm(rows, 'h2x1'):
            b['metrics']['rps'] = 94.99
        for b in arm(rows, 'h2x4'):
            b['metrics']['p99_ms'] = 2.01
        for b in arm(rows, 'rate'):
            b['cpu_us_per_ok'] = 105.01
        verdict = evaluate(rows, 'follow')
        self.assertEqual(verdict['reasons'], ['rate_cpu_increase', 'h2x1_rps_loss', 'h2x4_p99'])
        self.assertIsNone(verdict['isolate_case'])

    def test_rate_quality(self):
        for variant in ('A', 'B'):
            rows = fixture('follow')
            r = arm(rows, 'rate', variant)[0]
            m = r['metrics']
            m.update(ok=35964, started=35964, missed=36, p99_ms=10)
            r['upstream']['calls'] = 35964
            self.assertTrue(evaluate(rows, 'follow')['passed'])
            m.update(ok=35963, started=35963, missed=37)
            r['upstream']['calls'] = 35963
            self.assertFalse(evaluate(rows, 'follow')['valid'])
            r['slo'] = False
            self.assertIn(variant+'_rate_quality', evaluate(rows, 'follow')['reasons'])
            m.update(ok=35999, started=36000, missed=0, errors=1, timeouts=1)
            r['upstream']['calls'] = 36000
            r['slo'] = True
            self.assertIn(variant+'_errors', evaluate(rows, 'follow')['reasons'])

    def test_isolation_is_diagnostic_only(self):
        for case in ('closed', 'wide'):
            result = evaluate(isolation(case), 'isolate', case)
            self.assertTrue(result['valid'])
            self.assertFalse(result['passed'])
            self.assertIsNone(result['isolate_case'])
            pairs = result['cases'][case]['pairs']
            self.assertEqual(pairs['B/A']['median']['cpu'], 10)
            self.assertEqual(pairs['C/B']['median']['cpu'], -10)
            self.assertEqual(pairs['C/A']['median']['cpu'], -1)
            self.assertEqual(pairs['C/B']['median']['rps'], 50)
            self.assertEqual(pairs['C/B']['improved']['cpu'], 4)
            self.assertIsNone(pairs['C/B']['median']['new'])
            json.dumps(result, allow_nan=False)

    def test_invalid_never_selects_isolation(self):
        for phase, case, rows in [('primary', None, fixture()), ('follow', None, fixture('follow')),
                                  ('isolate', 'wide', isolation('wide'))]:
            for bad in [rows[:-1], rows[::-1], rows+rows[:1]]:
                result = evaluate(bad, phase, case)
                self.assertFalse(result['valid'])
                self.assertIsNone(result['isolate_case'])
            rows[1]['window_ns'] = rows[0]['window_ns']
            self.assertFalse(evaluate(rows, phase, case)['valid'])
        rows = isolation('closed')
        rows[2]['warmup'].update(ok=299, errors=1, timeouts=1)
        self.assertFalse(evaluate(rows, 'isolate', 'closed')['valid'])
