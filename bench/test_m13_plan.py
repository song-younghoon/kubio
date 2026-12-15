"""Offline M13 fixtures only. No sockets, builds or trial output required."""
from collections import Counter
from copy import deepcopy
import json
import unittest

from m13_plan import follow, plan, selection


def fixture(branch=None):
    rows = []
    for j in plan('follow' if branch else 'primary', branch):
        rate = j['case'] == 'rate'
        m = dict(rps=12000 if rate else 100, p99_ms=1, ok=60000 if rate else 400,
                 errors=0, timeouts=0, missed=0, planned=60000 if rate else 0)
        rows.append(dict(job=j, metrics=m, cpu_us_per_ok=100, slo=True if rate else None))
    return rows


def set_arm(rows, variant, rps=None, cpu=None, p99=None, case=None, blocks=range(1, 5)):
    for row in rows:
        job = row['job']
        if job['variant'] != variant or job['block'] not in blocks or case and job['case'] != case:
            continue
        if rps is not None:
            row['metrics']['rps'] = rps
        if cpu is not None:
            row['cpu_us_per_ok'] = cpu
        if p99 is not None:
            row['metrics']['p99_ms'] = p99
            if job['case'] == 'rate':
                row['slo'] = p99 <= 10


class Primary(unittest.TestCase):
    def test_order_balance(self):
        jobs = plan('primary')
        orders = [[j['variant'] for j in jobs if j['block'] == i] for i in range(1, 5)]
        self.assertEqual(orders, [['A', 'A', 'R2', 'C1', 'R1'], ['R2', 'R1', 'A', 'A', 'C1'],
                                  ['R1', 'C1', 'R2', 'A', 'A'], ['C1', 'A', 'A', 'R1', 'R2']])
        for order in orders:
            order.remove('A')
        for column in zip(*orders):
            self.assertEqual(set(column), {'A', 'R2', 'R1', 'C1'})
        self.assertEqual(Counter(j['reverse'] for j in jobs if j['variant'] == 'R2'), {True: 2, False: 2})

    def test_symmetric_control_and_sensitivity(self):
        rows = fixture()
        # Each block has two independent, adjacent A launches.
        controls = [r for r in rows if r['job']['variant'] == 'A']
        for i, r in enumerate(controls):
            r['metrics']['rps'] = 80 if i % 2 == 0 else 120
            r['metrics']['p99_ms'] = 1 if i % 2 == 0 else 3
            r['cpu_us_per_ok'] = 95 if i % 2 == 0 else 105
        set_arm(rows, 'R1', 110, 94)
        result = selection(rows)
        self.assertTrue(result['valid'])
        self.assertIsNone(result['branch'])
        self.assertEqual(result['aa']['rps'], dict(values=[40]*4, median=40, max=40))
        self.assertEqual(result['aa']['p99']['median'], 100)
        self.assertEqual(result['thresholds'], dict(rps=40, cpu=10))
        self.assertEqual(result['blocks'][0]['A'], dict(rps=100, cpu=100, p99=2))
        self.assertEqual(result['contrasts']['R1/A']['median'], dict(rps=10, cpu=-6, p99=-50))
        self.assertEqual(result['sensitivity']['R1']['reversal'], ['rps'])
        self.assertEqual(result['sensitivity']['R1']['A1']['rps'], 37.5)
        self.assertAlmostEqual(result['sensitivity']['R1']['A2']['rps'], -100/12)
        json.dumps(result, allow_nan=False)

    def test_controls_are_block_specific(self):
        rows = fixture()
        rows[1]['metrics']['rps'] = 300
        result = selection(rows)
        self.assertEqual(result['aa']['rps'], dict(values=[100, 0, 0, 0], median=0, max=100))
        self.assertEqual(result['contrasts']['R2/A']['changes'][0]['rps'], -50)

    def test_minimum_gains_are_strict(self):
        rows = fixture()
        for rps, cpu in [(105, 95), (110, 97)]:
            set_arm(rows, 'R1', rps, cpu)
            self.assertIsNone(selection(rows)['branch'])
        set_arm(rows, 'R1', 105.01, 96.99)
        self.assertEqual(selection(rows)['branch'], 'R1')

    def test_preference_and_joint_wins(self):
        rows = fixture()
        set_arm(rows, 'C1', 125, 90)
        self.assertEqual(selection(rows)['branch'], 'C1')
        set_arm(rows, 'R1', 120, 94)
        self.assertEqual(selection(rows)['branch'], 'R1')
        set_arm(rows, 'C1', 127, 90)
        self.assertEqual(selection(rows)['branch'], 'C1')
        set_arm(rows, 'C1', cpu=102, blocks=[1])
        set_arm(rows, 'C1', rps=95, blocks=[2])
        result = selection(rows)
        self.assertEqual(result['contrasts']['C1/A']['joint'], 2)
        self.assertEqual(result['contrasts']['C1/A']['improved']['cpu'], 3)
        self.assertEqual(result['branch'], 'R1')

    def test_latency_exclusion(self):
        rows = fixture()
        set_arm(rows, 'R1', 120, 90, 2)
        set_arm(rows, 'R1', p99=2.001, blocks=[1])
        self.assertEqual(selection(rows)['branch'], 'R1')
        set_arm(rows, 'R1', p99=3, blocks=[2])
        result = selection(rows)
        self.assertIsNone(result['branch'])
        self.assertEqual(result['contrasts']['R1/A']['spikes'][1],
                         dict(block=2, candidate_ms=3, baseline_ms=1))

    def test_skip_or_diagnose(self):
        rows = fixture()
        self.assertIsNone(selection(rows)['branch'])
        set_arm(rows, 'R2', 104, 99, blocks=[1, 2, 3])
        self.assertEqual(selection(rows)['branch'], 'distribution')
        set_arm(rows, 'R1', 104, blocks=[1])
        self.assertIsNone(selection(rows)['branch'])

    def test_incomplete_or_failed(self):
        original = fixture()
        set_arm(original, 'R1', 110, 90)
        for rows in (original[:-1], original + original[:1], [original[0]] + original,
                     [original[0], original[0]] + original[2:]):
            self.assertIsNone(selection(rows)['branch'])
        for field, value in [('ok', 0), ('errors', 1), ('rps', float('nan')), ('missed', 1)]:
            rows = deepcopy(original)
            rows[0]['metrics'][field] = value
            self.assertFalse(selection(rows)['valid'])


class Follow(unittest.TestCase):
    def test_rate_order_and_h2(self):
        for candidate in ('R1', 'C1'):
            rows = fixture(candidate)
            ax = ['A', candidate]
            xa = ax[::-1]
            self.assertEqual([r['job']['variant'] for r in rows], ax+xa+xa+ax+ax+xa+ax+xa)
            self.assertEqual([r['job']['case'] for r in rows], ['rate']*8+['h2x1']*4+['h2x4']*4)
            self.assertEqual(follow(rows, candidate)['recommendation'], candidate)
            self.assertIsNone(follow(rows[:8], candidate)['recommendation'])
            self.assertIsNone(follow(rows, 'C1' if candidate == 'R1' else 'R1')['recommendation'])

    def test_failing_baseline_and_ticket_accounting(self):
        rows = fixture('C1')
        m = rows[0]['metrics']
        m.update(ok=59940, errors=1, timeouts=1, missed=59, p99_ms=10)
        self.assertEqual(follow(rows, 'C1')['recommendation'], 'C1')
        m.update(ok=59939, missed=60)
        self.assertFalse(follow(rows, 'C1')['valid'])  # stale SLO field
        rows[0]['slo'] = False
        result = follow(rows, 'C1')
        self.assertEqual(result['reasons'], ['rate_quality'])
        self.assertIsNone(result['recommendation'])
        m['missed'] = 61
        self.assertFalse(follow(rows, 'C1')['valid'])

    def test_regression_limits(self):
        rows = fixture('R1')
        set_arm(rows, 'R1', cpu=105, p99=2, case='rate')
        set_arm(rows, 'R1', rps=90, case='h2x1')
        self.assertEqual(follow(rows, 'R1')['recommendation'], 'R1')
        set_arm(rows, 'R1', cpu=106, p99=2.01, case='rate', blocks=[1, 2, 3])
        set_arm(rows, 'R1', rps=89, case='h2x4')
        set_arm(rows, 'R1', rps=89, case='h2x1', blocks=[1])
        result = follow(rows, 'R1')
        self.assertEqual(result['reasons'], ['rate_cpu', 'rate_p99', 'h2x4_throughput'])
        self.assertIsNone(result['recommendation'])
        self.assertEqual(len(result['contrasts']['rate']['spikes']), 3)
        json.dumps(result, allow_nan=False)

    def test_diagnostic_never_reselects(self):
        rows = fixture('distribution')
        set_arm(rows, 'R1', 145, 85)
        result = follow(rows, 'distribution')
        self.assertEqual(len(rows), 8)
        self.assertEqual(set(result['contrasts']), {'closed', 'wide'})
        self.assertEqual(result['reasons'], ['diagnostic_only'])
        self.assertIsNone(result['recommendation'])
