"""Exercise M14 arithmetic and missing-field handling before any new traffic."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from m14_plan import evaluate, plan


def fixture():
    rows = []
    for i, job in enumerate(plan('score')):
        counts = dict(client_connections=32 if job['case'] == 'closed' else 128, started=100,
                      ok=100, planned=0, errors=0, missed=0, timeouts=0, http_503=0)
        g = job['variant'] == 'G'
        rows.append(dict(job=job, warmup=counts, window_ns=dict(sent=3*i+1, received=3*i+2),
                         metrics=dict(counts, rps=110 if g else 100, p50_ms=0.5, p99_ms=1),
                         cpu_us_per_ok=95 if g else 100, upstream=dict(calls=100, connections=2),
                         resources=dict(peak=dict(servers=dict(pss_kib=5000, fds=100)))))
    return rows


def arm(rows, case='closed', variant='G', blocks=(1, 2, 3, 4)):
    return [r for r in rows if r['job']['variant'] == variant and r['job']['case'] == case
            and r['job']['block'] in blocks]


class Plan(unittest.TestCase):
    def test_order(self):
        cause = plan('cause')
        self.assertEqual(''.join(j['variant'] for j in cause), 'ALGLGAGAL')
        self.assertTrue(all(j['case'] == 'wide' and j['group'] == 'cause' for j in cause))
        score = plan('score')
        self.assertEqual(''.join(j['variant'] for j in score), 'AAG'*2 + 'GAA'*4 + 'AAG'*2)
        self.assertEqual([j['case'] for j in score],
                         [c for c in ['closed', 'wide', 'wide', 'closed']*2 for _ in range(3)])
        self.assertEqual([j['block'] for j in score], [i for i in range(1, 5) for _ in range(6)])
        self.assertFalse(any(j['reverse'] for j in cause + score))
        with self.assertRaises(ValueError):
            plan('extended')

    def test_original_sample_schema(self):
        # Use recorded row fields exactly as stored, only substituting job labels
        # and nonoverlapping windows for this offline schema compatibility check.
        prev = Path(__file__).parent / 'results/m13/follow.json'
        recorded = json.loads(prev.read_text())['rows']
        rows = []
        for i, job in enumerate(plan('score')):
            source = next(r for r in recorded if r['job']['case'] == job['case']
                          and r['job']['variant'] == 'A')
            rows.append(dict(source, job=job,
                             window_ns=dict(source['window_ns'], sent=i*2+1, received=i*2+2)))
        result = evaluate(rows)
        self.assertTrue(result['valid'], result)
        self.assertFalse(result['passed'])
        for case in ('closed', 'wide'):
            self.assertEqual(result['cases'][case]['aa']['rps']['values'], [0]*4)
        json.dumps(result, allow_nan=False)

    def test_block_local_means_and_sensitivity(self):
        rows = fixture()
        for i, a in enumerate(arm(rows, variant='A')):
            a['metrics'].update(rps=80 if i % 2 == 0 else 120, p99_ms=1 if i % 2 == 0 else 3)
            a['cpu_us_per_ok'] = 90 if i % 2 == 0 else 110
        result = evaluate(rows)
        self.assertTrue(result['valid'])
        self.assertEqual(result['reasons'], ['closed_rps', 'closed_cpu', 'closed_reversal'])
        c = result['cases']['closed']
        self.assertEqual(c['aa']['rps'], dict(values=[40]*4, median=40, max=40))
        self.assertEqual(c['aa']['p99']['median'], 100)
        self.assertEqual(c['thresholds'], dict(rps=40, cpu=20))
        self.assertEqual(c['median']['p99'], -50)
        self.assertEqual(c['sensitivity']['reversal'], ['rps', 'cpu'])
        self.assertEqual(c['sensitivity']['A1']['rps'], 37.5)
        self.assertAlmostEqual(c['sensitivity']['A2']['rps'], -100/12)
        self.assertEqual(result['cases']['wide']['thresholds'], dict(rps=5, cpu=5))
        arm(rows, variant='A')[0]['metrics']['rps'] = 120
        c = evaluate(rows)['cases']['closed']
        self.assertEqual(c['aa']['rps']['values'], [0, 40, 40, 40])
        self.assertAlmostEqual(c['changes'][0]['rps'], -100/12)

    def test_strict_minimum_and_joint(self):
        rows = fixture()
        for r in arm(rows):
            r['metrics']['rps'] = 105
            r['cpu_us_per_ok'] = 97
        self.assertEqual(evaluate(rows)['reasons'], ['closed_rps', 'closed_cpu'])
        for r in arm(rows):
            r['metrics']['rps'] = 105.01
            r['cpu_us_per_ok'] = 96.99
        self.assertTrue(evaluate(rows)['passed'])
        arm(rows)[0]['metrics']['rps'] = 98
        self.assertTrue(evaluate(rows)['passed'])
        arm(rows)[1]['cpu_us_per_ok'] = 103
        result = evaluate(rows)
        self.assertEqual(result['reasons'], ['closed_joint'])
        self.assertEqual(result['cases']['closed']['joint'], 2)
        self.assertEqual(result['cases']['closed']['improved']['cpu'], 3)

    def test_wide_regression(self):
        rows = fixture()
        for r in arm(rows, 'wide'):
            r['metrics']['rps'] = 95
            r['cpu_us_per_ok'] = 105
        self.assertTrue(evaluate(rows)['passed'])
        for r in arm(rows, 'wide'):
            r['metrics']['rps'] = 94.99
            r['cpu_us_per_ok'] = 105.01
        self.assertEqual(evaluate(rows)['reasons'], ['wide_rps', 'wide_cpu'])
        for i, a in enumerate(arm(rows, 'wide', 'A')):
            a['metrics']['rps'] = a['cpu_us_per_ok'] = 96 if i % 2 else 104
        result = evaluate(rows)
        self.assertTrue(result['passed'])
        self.assertEqual(result['cases']['wide']['thresholds'], dict(rps=8, cpu=8))

    def test_latency_per_case(self):
        rows = fixture()
        for case in ('closed', 'wide'):
            for r in arm(rows, case):
                r['metrics']['p99_ms'] = 2
            arm(rows, case)[0]['metrics']['p99_ms'] = 2.01
        self.assertTrue(evaluate(rows)['passed'])
        for case in ('closed', 'wide'):
            arm(rows, case)[2]['metrics']['p99_ms'] = 3
        result = evaluate(rows)
        self.assertEqual(result['reasons'], ['closed_p99', 'wide_p99'])
        self.assertEqual(result['cases']['wide']['spikes'][1],
                         dict(block=3, baseline_ms=1, candidate_ms=3))

    def test_resources_and_quantiles(self):
        rows = fixture()
        for r in arm(rows):
            r['metrics']['p50_ms'] = 0.4
            r['resources']['peak']['servers'].update(pss_kib=5500, fds=80)
            r['upstream']['connections'] = 0
        c = evaluate(rows)['cases']['closed']
        self.assertEqual(c['median']['p50'], -20)
        self.assertEqual(c['median']['pss_kib'], 10)
        self.assertEqual(c['median']['fds'], -20)
        self.assertAlmostEqual(c['median']['reuse'], 200/98)
        self.assertEqual(c['improved']['reuse'], 4)
        for r in arm(rows, variant='A'):
            r['upstream']['connections'] = 100
        c = evaluate(rows)['cases']['closed']
        self.assertIsNone(c['median']['reuse'])
        self.assertIsNone(c['aa']['reuse']['median'])

    def test_invalid_or_missing(self):
        original = fixture()
        for rows in (original[:-1], original+original[:1], original[::-1],
                     [original[0], deepcopy(original[0])] + original[2:]):
            self.assertFalse(evaluate(rows)['valid'])
        for phase in ('metrics', 'warmup'):
            for field in ('ok', 'started', 'planned', 'errors', 'timeouts', 'missed', 'http_503'):
                rows = fixture()
                sample = arm(rows, 'wide')[0][phase]
                sample[field] = 1
                self.assertFalse(evaluate(rows)['valid'])
                del sample[field]
                self.assertFalse(evaluate(rows)['valid'])
        for key in ('rps', 'p50_ms', 'p99_ms'):
            rows = fixture()
            rows[1]['metrics'][key] = float('nan')
            self.assertFalse(evaluate(rows)['valid'])
            del rows[1]['metrics'][key]
            self.assertFalse(evaluate(rows)['passed'])
