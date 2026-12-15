"""Offline tests for the M15 numerical gates. No servers or generators."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from m15_plan import evaluate, plan


def fixture(phase='primary'):
    rows = []
    for i, job in enumerate(plan(phase)):
        case = job['case']
        h2 = case.startswith('h2')
        count = dict(closed=32, wide=128, rate=32, h2x1=1, h2x4=4)[case]

        def window(seconds):
            tickets = 12000*seconds if case == 'rate' else 0
            return dict(seconds=seconds, client_connections=count, ok=tickets or 300,
                        started=tickets or 300, errors=0, missed=0, timeouts=0, http_503=0,
                        planned=tickets, protocol='HTTP/2.0' if h2 else 'HTTP/1.1',
                        alpn='h2' if h2 else '', tls_version='TLS 1.3' if h2 else '')

        m = dict(window(3), rps=12000 if case == 'rate' else 100, p50_ms=0.5, p99_ms=1,
                 histogram={'500000': 150, '1000000': 149, '16000000': 1})
        if case == 'rate':
            m['histogram']['500000'] += 35700
        rows.append(dict(job=job, window_ns=dict(sent=3*i+1, received=3*i+2),
                         warmup=window(1), metrics=m, slo=True if case == 'rate' else None,
                         cpu_us_per_ok=95 if job['variant'] == 'B' else 100,
                         upstream=dict(calls=m['ok'], connections=0),
                         resources=dict(peak=dict(servers=dict(pss_kib=5000, fds=100)))))
    return rows


def arm(rows, case='closed', variant='B'):
    return [r for r in rows if r['job']['case'] == case and r['job']['variant'] == variant]


class Plan(unittest.TestCase):
    def test_schedule(self):
        primary = plan('primary')
        self.assertEqual(''.join(j['variant'] for j in primary), 'AAB'*2+'BAA'*4+'AAB'*2)
        self.assertEqual([j['block'] for j in primary], [i for i in range(1, 5) for _ in range(6)])
        self.assertEqual([j['case'] for j in primary],
                         [c for c in ['closed', 'wide', 'wide', 'closed']*2 for _ in range(3)])
        follow = plan('follow')
        self.assertEqual([j['case'] for j in follow], ['rate']*4+['h2x1']*4+['h2x4']*4)
        self.assertEqual(''.join(j['variant'] for j in follow), 'ABBA'*3)
        self.assertEqual([j['block'] for j in follow], [1, 1, 2, 2]*3)
        self.assertFalse(any(j['reverse'] for j in primary+follow))
        with self.assertRaises(ValueError):
            plan('extended')

    def test_recorded_format(self):
        # Same 24 ordered windows as M14. Relabel jobs only, never score as M15.
        path = Path(__file__).parent / 'results/m14/score.json'
        rows = [r for r in json.loads(path.read_text())['rows'] if r['job']['group'] == 'score']
        for r in rows:
            r['job']['group'] = 'primary'
            if r['job']['variant'] == 'G':
                r['job']['variant'] = 'B'
        result = evaluate(rows, 'primary')
        self.assertTrue(result['valid'], result.get('error'))
        self.assertFalse(result['passed'])
        for key in ('rps', 'cpu', 'p99'):
            c = result['cases']['closed']
            self.assertAlmostEqual(c['blocks'][0]['A'][key],
                                   (c['blocks'][0]['A1'][key]+c['blocks'][0]['A2'][key])/2)
        self.assertEqual(c['blocks'][0]['A1']['rps'], rows[0]['metrics']['rps'])
        self.assertEqual(c['blocks'][0]['A1']['worst_upper_ms'],
                         max(map(int, rows[0]['metrics']['histogram']))/1e6)
        json.dumps(result, allow_nan=False)

    def test_cpu_only_throughput_separate(self):
        rows = fixture()
        for r in arm(rows):
            r['cpu_us_per_ok'] = 97
            r['metrics']['rps'] = 105
        result = evaluate(rows, 'primary')
        self.assertEqual(result['reasons'], ['closed_cpu_saving'])
        self.assertFalse(result['throughput_gain'])
        for r in arm(rows):
            r['cpu_us_per_ok'] = 96.99
        self.assertTrue(evaluate(rows, 'primary')['passed'])
        for r in arm(rows)[:3]:
            r['metrics']['rps'] = 105.01
        self.assertTrue(evaluate(rows, 'primary')['throughput_gain'])
        for r in arm(rows)[:2]:
            r['metrics']['rps'] = 100
            r['cpu_us_per_ok'] = 100
        for r in arm(rows)[2:]:
            r['metrics']['rps'] = 111
            r['cpu_us_per_ok'] = 90
        result = evaluate(rows, 'primary')
        self.assertFalse(result['throughput_gain'])
        self.assertEqual(result['reasons'], ['closed_cpu_wins'])

    def test_block_local_threshold_and_sensitivity(self):
        rows = fixture()
        for i, a in enumerate(arm(rows, variant='A')):
            a['cpu_us_per_ok'] = 96 if i % 2 == 0 else 104
            a['metrics']['rps'] = 95 if i % 2 == 0 else 105
        for b in arm(rows):
            b['metrics']['rps'] = 110
        result = evaluate(rows, 'primary')
        self.assertFalse(result['throughput_gain'])
        self.assertEqual(result['reasons'], ['closed_cpu_saving'])
        c = result['cases']['closed']
        self.assertEqual(c['aa']['cpu'], dict(values=[8]*4, median=8, max=8))
        self.assertEqual(c['thresholds'], dict(cpu=8, rps=10, throughput=10))
        self.assertAlmostEqual(c['sensitivity']['A1']['cpu'], -100/96)
        self.assertIsNone(c['median']['new'])  # 0/0 has no relative change.
        rows = fixture()
        for b, cost in zip(arm(rows), (90, 90, 112, 99)):
            b['cpu_us_per_ok'] = cost
        a = arm(rows, variant='A')
        a[-2]['cpu_us_per_ok'], a[-1]['cpu_us_per_ok'] = 80, 120
        result = evaluate(rows, 'primary')
        self.assertEqual(result['reasons'], ['closed_cpu_sensitivity'])
        self.assertEqual(result['cases']['closed']['median']['cpu'], -5.5)

    def test_width_guards(self):
        rows = fixture()
        for case in ('closed', 'wide'):
            for b in arm(rows, case):
                b['metrics'].update(rps=97, p99_ms=2)
            arm(rows, case)[0]['metrics']['p99_ms'] = 2.01
        for b in arm(rows, 'wide')[:3]:
            b['cpu_us_per_ok'] = 103
        self.assertTrue(evaluate(rows, 'primary')['passed'])
        arm(rows, 'wide')[3]['cpu_us_per_ok'] = 100.01
        self.assertEqual(evaluate(rows, 'primary')['reasons'], ['wide_cpu_all'])
        for case in ('closed', 'wide'):
            for b in arm(rows, case):
                b['metrics']['rps'] = 96.99
            arm(rows, case)[2]['metrics']['p99_ms'] = 3
        for b in arm(rows, 'wide')[:3]:
            b['cpu_us_per_ok'] = 103.01
        self.assertEqual(evaluate(rows, 'primary')['reasons'],
                         ['closed_rps_loss', 'closed_p99', 'wide_rps_loss',
                          'wide_cpu_increase', 'wide_p99', 'wide_cpu_all'])

    def test_follow_quality_and_errors(self):
        for variant in ('A', 'B'):
            rows = fixture('follow')
            r = arm(rows, 'rate', variant)[1]
            m = r['metrics']
            m.update(started=35964, ok=35964, missed=36, p99_ms=10)
            r['upstream']['calls'] = m['ok']
            self.assertTrue(evaluate(rows, 'follow')['passed'])
            m.update(started=35963, ok=35963, missed=37)
            r['upstream']['calls'] = m['ok']
            self.assertFalse(evaluate(rows, 'follow')['valid'])  # stale SLO label
            r['slo'] = False
            self.assertEqual(evaluate(rows, 'follow')['reasons'], [variant+'_rate_quality'])
            m.update(started=36000, ok=36000, missed=0, p99_ms=10.01)
            r['upstream']['calls'] = m['ok']
            self.assertEqual(evaluate(rows, 'follow')['reasons'], [variant+'_rate_quality'])
            m.update(ok=35999, errors=1, timeouts=1, p99_ms=5)
            r['slo'] = True
            self.assertEqual(evaluate(rows, 'follow')['reasons'], [variant+'_errors'])

    def test_follow_independent_pairs(self):
        rows = fixture('follow')
        for case in ('rate', 'h2x1', 'h2x4'):
            for r in arm(rows, case):
                r['cpu_us_per_ok'] = 105
                r['metrics'].update(p99_ms=2, rps=95)
            b = arm(rows, case)[0]
            b['cpu_us_per_ok'] = 106
            b['metrics'].update(p99_ms=3, rps=94)
        self.assertTrue(evaluate(rows, 'follow')['passed'])
        arm(rows, 'h2x1')[1]['metrics']['rps'] = 94.99
        arm(rows, 'h2x4')[1]['metrics']['p99_ms'] = 2.01
        arm(rows, 'rate')[1]['cpu_us_per_ok'] = 105.01
        self.assertEqual(evaluate(rows, 'follow')['reasons'],
                         ['rate_cpu_increase', 'h2x1_rps_loss', 'h2x4_p99'])

    def test_incomplete_and_bad_input(self):
        for phase in ('primary', 'follow'):
            full = fixture(phase)
            for rows in (full[:-1], full[::-1], full+full[:1], [full[0], deepcopy(full[0])]+full[2:]):
                self.assertFalse(evaluate(rows, phase)['valid'])
            for name in ('metrics', 'warmup'):
                for key in ('ok', 'errors', 'missed', 'timeouts', 'http_503', 'planned',
                            'started', 'alpn', 'client_connections', 'seconds'):
                    rows = fixture(phase)
                    del rows[0][name][key]
                    self.assertFalse(evaluate(rows, phase)['valid'])
            for key in ('rps', 'p50_ms', 'p99_ms'):
                rows = fixture(phase)
                rows[0]['metrics'][key] = float('nan')
                self.assertFalse(evaluate(rows, phase)['valid'])
            rows = fixture(phase)
            rows[0]['upstream']['calls'] = 0
            self.assertFalse(evaluate(rows, phase)['valid'])
        rows = fixture()
        rows[0]['warmup'].update(ok=299, errors=1, http_503=1)
        self.assertFalse(evaluate(rows, 'primary')['valid'])
        rows = fixture('follow')
        rows[0]['metrics']['missed'] = 1
        self.assertFalse(evaluate(rows, 'follow')['valid'])
        rows = fixture('follow')
        arm(rows, 'h2x4')[0]['metrics']['client_connections'] = 1
        self.assertFalse(evaluate(rows, 'follow')['valid'])
