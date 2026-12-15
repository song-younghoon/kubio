"""M18 schedules and strict numerical gates using offline synthetic lanes."""
import json
import unittest

from m18_plan import BODY_HASH, FOLLOW, PRIMARY, RULES, body_bytes, duration, evaluate, plan
from test_m17_plan import arm, window


def update(row, cpu=100, rps=10000, p99=1, new=120, missed=0):
    case, phase = row['job']['case'], row['job']['group']
    size = body_bytes(phase, case)
    m = window(case, size, duration(phase), 12000 if case == 'rate' else rps, p99, missed)
    quality = None if case != 'rate' else p99 <= 10 and missed*1000 <= m['planned']
    row.update(metrics=m, cpu_us_per_ok=cpu, slo=quality,
               upstream=dict(calls=m['ok'], h1=m['ok'], connections=new, first=new, unused=0, closed=new))
    row['resources']['servers'] = [dict(user_s=cpu*m['ok']/2e6, system_s=cpu*m['ok']/2e6)]


def fixture(phase='primary', case=None):
    rows = []
    for i, job in enumerate(plan(phase, case)):
        c = job['case']
        w = window(c, body_bytes(phase, c), 1, 12000)
        row = dict(job=job, targets=[9090, 9090], warmup=w,
                   window_ns=dict(sent=3*i+1, received=3*i+2),
                   warmup_origin=dict(calls=12000, h1=12000, connections=42, first=35, unused=2, closed=3),
                   resources=dict(peak=dict(servers=dict(pss_kib=10000, fds=99))))
        if c == 'wide' and job['variant'] == 'X':
            update(row, cpu=93, new=84)
        else:
            update(row)
        rows.append(row)
    return rows


class Plan(unittest.TestCase):
    def test_schedules(self):
        json.dumps(RULES, allow_nan=False)
        self.assertEqual(''.join(j['variant'] for j in plan('diag')), 'ACBTCTABTBCABATC')
        self.assertEqual(''.join(j['variant'] for j in plan('primary')), 'AAX'*2+'XAA'*4+'AAX'*2)
        self.assertEqual([j['case'] for j in plan('primary')],
                         [c for c in ('closed', 'wide', 'wide', 'closed')*2 for _ in range(3)])
        self.assertEqual([j['case'] for j in plan('follow')], [c for c in FOLLOW for _ in range(4)])
        self.assertEqual(''.join(j['variant'] for j in plan('follow')), 'AXXA'*4)
        for phase in ('diag', 'primary', 'isolate'):
            self.assertEqual(body_bytes(phase, 'closed'), 1024)
        self.assertEqual(body_bytes('follow', 'closed'), 65536)
        for phase, case in [('isolate', None), ('primary', 'closed'), ('follow', 'wide'), ('L4', None)]:
            with self.assertRaises(ValueError):
                plan(phase, case)

    def test_diagnosis_and_isolation_are_never_scores(self):
        rows = fixture('diag')
        for v, cost in zip('ACTB', [100, 95, 125, 110], strict=True):
            for r in arm(rows, 'closed', v):
                update(r, cpu=cost)
        d = evaluate(rows, 'diag')
        self.assertTrue(d['valid'])
        self.assertFalse(d['passed'])
        pairs = d['cases']['closed']['pairs']
        self.assertEqual(set(pairs), {'B/A', 'T/A', 'C/A', 'B/C', 'B/T'})
        self.assertEqual(pairs['B/T']['median']['cpu'], -12)
        self.assertEqual(pairs['C/A']['changes'][2]['cpu'], -5)
        for case in PRIMARY:
            rows = fixture('isolate', case)
            self.assertEqual(''.join(r['job']['variant'] for r in rows), 'AXYYXA')
            d = evaluate(rows, 'isolate', case)
            self.assertTrue(d['valid'])
            self.assertFalse(d['passed'])
            self.assertEqual(set(d['cases'][case]['pairs']), {'X/A', 'Y/X', 'Y/A'})

    def test_wide_cpu_aa_and_consistency(self):
        rows = fixture()
        self.assertTrue(evaluate(rows, 'primary')['passed'])
        controls = arm(rows, 'wide', 'A')
        for i, r in enumerate(controls):
            update(r, cpu=96 if i % 2 else 104)
        d = evaluate(rows, 'primary')
        self.assertEqual(d['cases']['wide']['gain']['threshold'], 8)
        self.assertEqual(d['reasons'], ['wide_cpu_minimum'])
        self.assertEqual(d['isolate_case'], 'wide')
        rows = fixture()
        candidates = arm(rows, 'wide', 'X')
        for r in candidates:
            update(r, cpu=95, new=60)
        self.assertFalse(evaluate(rows, 'primary')['passed'])
        for r, cost in zip(candidates, (80, 80, 100, 100), strict=True):
            update(r, cpu=cost, new=60)
        self.assertFalse(evaluate(rows, 'primary')['passed'])
        update(candidates[2], cpu=99, new=60)
        self.assertTrue(evaluate(rows, 'primary')['passed'])

    def test_accept_goal_separate_from_consistency_and_aa_gap(self):
        rows = fixture()
        d = evaluate(rows, 'primary')
        self.assertTrue(d['connection_review']['goal_met'])
        x = arm(rows, 'wide', 'X')
        for r in x:
            update(r, cpu=93, new=100)
        d = evaluate(rows, 'primary')
        self.assertTrue(d['passed'])
        self.assertFalse(d['connection_review']['goal_met'])
        self.assertAlmostEqual(d['connection_review']['saving_pct'], 100/6)
        # Twice the baseline RPS, so 300 accepts = 50 per 10k vs 40.
        for r in x[:3]:
            update(r, cpu=93, new=300, rps=20000)
        d = evaluate(rows, 'primary')
        self.assertEqual(d['connection_review']['blocks'], [1, 2, 3])
        self.assertIn('wide_accept_increase', d['reasons'])
        self.assertIn('wide_accept_consistency', d['reasons'])

    def test_zero_baseline_and_first_use(self):
        rows = fixture()
        for a in arm(rows, 'wide', 'A'):
            update(a, new=0)
        for x in arm(rows, 'wide', 'X'):
            update(x, cpu=90, new=0)
            x['upstream']['first'] = 3
        d = evaluate(rows, 'primary')
        self.assertIsNone(d['connection_review']['saving_pct'])
        self.assertIn('new_per_10k', d['cases']['wide']['absolute_units'])
        self.assertEqual(d['cases']['wide']['blocks'][0]['X']['first_per_10k'], 1)
        self.assertFalse(d['passed'])

    def test_closed_guard_does_not_expand_with_aa(self):
        rows = fixture()
        for i, r in enumerate(arm(rows, 'closed', 'A')):
            update(r, cpu=92 if i % 2 else 108, rps=9000 if i % 2 else 11000)
        d = evaluate(rows, 'primary')
        self.assertEqual(d['isolate_case'], 'closed')
        self.assertEqual(set(d['reasons']), {'closed_cpu_uncertain', 'closed_rps_uncertain'})
        for r in arm(rows, 'closed', 'X'):
            update(r, cpu=106, rps=9400, p99=2.1)
        d = evaluate(rows, 'primary')
        self.assertTrue({'closed_cpu_increase', 'closed_rps_loss', 'closed_cpu_repeated',
                         'closed_rps_repeated', 'closed_p99'} <= set(d['reasons']))

    def test_repeated_unused_closures_flagged_for_manual_review(self):
        rows = fixture()
        for x in arm(rows, 'closed', 'X')[:3]:
            x['upstream']['unused'] = 1
        review = evaluate(rows, 'primary')['cases']['closed']['unused_review']
        self.assertTrue(review['required'])
        self.assertEqual(review['blocks'], [1, 2, 3])
        x['upstream']['unused'] = 121
        self.assertFalse(evaluate(rows, 'primary')['valid'])

    def test_strict_three_and_p99(self):
        for case in PRIMARY:
            rows = fixture()
            x = arm(rows, case, 'X')
            for r in x:
                update(r, cpu=103 if case == 'closed' else 90, rps=9700, new=40, p99=2)
            self.assertTrue(evaluate(rows, 'primary')['passed'])
            for r in x[:2]:
                update(r, cpu=103.01 if case == 'closed' else 90, rps=9699, new=40, p99=2.01)
            d = evaluate(rows, 'primary')
            self.assertIn(case+'_p99', d['reasons'])
            self.assertIn(case+'_rps_loss', d['reasons'])
            if case == 'closed':
                self.assertIn('closed_cpu_increase', d['reasons'])

    def test_follow_quality_and_64k_cost(self):
        rows = fixture('follow')
        d = evaluate(rows, 'follow')
        self.assertTrue(d['passed'])
        self.assertEqual(d['cases']['closed']['blocks'][0]['X']['mib_s'], 625)
        self.assertEqual(d['cases']['closed']['blocks'][0]['X']['cpu_ms_gib'], 1638.4)
        for v in 'AX':
            rows = fixture('follow')
            r = arm(rows, 'rate', v)[0]
            update(r, p99=10, missed=24)
            self.assertTrue(evaluate(rows, 'follow')['passed'])
            update(r, missed=25)
            self.assertIn(v+'_rate_quality', evaluate(rows, 'follow')['reasons'])
        rows = fixture('follow')
        a, b = arm(rows, 'closed', 'X')
        update(a, cpu=106, rps=9400, p99=2.1)
        update(b, cpu=105, rps=9500, p99=2)
        self.assertTrue(evaluate(rows, 'follow')['passed'])
        update(b, cpu=105.01, rps=9499, p99=2.01)
        self.assertEqual(set(evaluate(rows, 'follow')['reasons']),
                         {'closed_cpu_increase', 'closed_rps_loss', 'closed_p99'})

    def test_invalid_ledger(self):
        for corruption in ('retry', 'incomplete', 'missing', 'overlap', 'hash', 'histogram'):
            rows = fixture()
            if corruption == 'retry':
                rows[0]['upstream']['calls'] += 1
                rows[0]['upstream']['h1'] += 1
            elif corruption == 'incomplete':
                rows.pop()
            elif corruption == 'missing':
                del rows[0]['upstream']['connections']
            elif corruption == 'overlap':
                rows[0]['window_ns'] = rows[1]['window_ns']
            elif corruption == 'hash':
                rows[0]['metrics']['sha256'] = BODY_HASH[65536]
            elif corruption == 'histogram':
                rows[0]['metrics']['lanes'][0]['histogram'] = {}
            with self.subTest(corruption=corruption):
                d = evaluate(rows, 'primary')
                self.assertFalse(d['valid'])
                self.assertIsNone(d['isolate_case'])


if __name__ == '__main__':
    unittest.main()
