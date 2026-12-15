"""Offline M17 metric and schedule checks with synthetic M16-style raw lanes."""
import json
from pathlib import Path
from statistics import median
import unittest

from m17_plan import BODY_HASH, FOLLOW, PRIMARY, RULES, body_bytes, connections, evaluate, plan


def window(case, size, seconds, rps, p99=1, missed=0):
    h2 = case.startswith('h2')
    n = int(case[-1]) if h2 else 2
    count = n if h2 else 128 if case == 'wide' else 32
    planned = 12000*seconds if case == 'rate' else 0
    ok = int(seconds*rps)-missed
    bin_ns = str(round(p99*1e6))

    def stats(total, tickets):
        return dict(ok=total, started=total, errors=0, http_503=0, timeouts=0,
                    planned=tickets, missed=tickets-total if tickets else 0, reused=total,
                    histogram={bin_ns:total}, p50_ms=p99, p95_ms=p99, p99_ms=p99,
                    seconds=seconds, rps=total/seconds)

    sockets = []
    lanes = []
    for i in range(n):
        lane_ok = ok//n + (i < ok % n)
        lanes.append(dict(stats(lane_ok, planned//n), port=9090))
        for j in range(count//n):
            requests = lane_ok//(count//n) + (j < lane_ok % (count//n))
            width = 32//count if h2 else 1
            sockets.append(dict(lane=i, dials=1, port=9090, client_port=4000+len(sockets),
                                ok=requests, errors=0, http_503=0, reused=requests,
                                concurrency=width, peak=width))
    return dict(stats(ok, planned), protocol='HTTP/2.0' if h2 else 'HTTP/1.1',
                alpn='h2' if h2 else '', tls_version='TLS 1.3' if h2 else '',
                lanes=lanes, sockets=sockets, client_connections=count, body_bytes=size,
                verified_bytes=size*ok, sha256=BODY_HASH[size])


def update(row, cpu=100, rps=10000, p99=1, new=0, missed=0):
    case = row['job']['case']
    phase = row['job']['group']
    if case == 'rate':
        rps = 12000
    seconds = 2 if phase == 'follow' else 3
    m = window(case, body_bytes(phase, case), seconds, rps, p99, missed)
    quality = None if case != 'rate' else (p99 <= 10 and missed*1000 <= m['planned'])
    row.update(metrics=m, cpu_us_per_ok=cpu, slo=quality,
               upstream=dict(calls=m['ok'], h1=m['ok'], connections=new, first=new))
    row['resources']['servers'] = [dict(user_s=cpu*m['ok']/2e6, system_s=cpu*m['ok']/2e6)]


def fixture(phase='primary', case=None):
    rows = []
    for i, job in enumerate(plan(phase, case)):
        c = job['case']
        w = window(c, body_bytes(phase, c), 1, 12000)
        row = dict(job=job, targets=[9090, 9090], warmup=w,
                   window_ns=dict(sent=3*i+1, received=3*i+2),
                   warmup_origin=dict(calls=12000, h1=12000, connections=42, first=35),
                   resources=dict(peak=dict(servers=dict(pss_kib=10000, fds=99))))
        update(row)
        rows.append(row)
    return rows


def arm(rows, case='wide', variant='B'):
    return [r for r in rows if r['job']['variant'] == variant and r['job']['case'] == case]


class Plan(unittest.TestCase):
    def test_schedule(self):
        json.dumps(RULES, allow_nan=False)
        primary = plan('primary')
        self.assertEqual([j['case'] for j in primary],
                         [c for c in ('wide', 'closed', 'closed', 'wide')*2 for _ in range(3)])
        self.assertEqual(''.join(j['variant'] for j in primary), 'AAB'*2+'BAA'*4+'AAB'*2)
        self.assertEqual([j['case'] for j in plan('follow')], [c for c in FOLLOW for _ in range(4)])
        self.assertEqual(''.join(j['variant'] for j in plan('follow')), 'ABBA'*4)
        self.assertEqual(body_bytes('primary', 'wide'), 1024)
        self.assertEqual(body_bytes('primary', 'closed'), 65536)
        self.assertEqual(body_bytes('isolate', 'closed'), 65536)
        self.assertTrue(all(body_bytes('follow', c) == 1024 for c in FOLLOW))
        for phase, case in [('isolate', None), ('primary', 'closed'), ('follow', 'wide'), ('L4', None)]:
            with self.assertRaises(ValueError):
                plan(phase, case)

    def test_empty_and_crossing_connections(self):
        empty = connections(0, 0, 2, 0, 1)
        self.assertIsNone(empty['new_per_10k'])
        self.assertIsNone(empty['new_per_call'])
        self.assertIsNone(empty['reuse'])
        self.assertEqual(empty['new_per_s'], 2)
        # Some accepts have no requests yet. Other sockets cross from warmup.
        self.assertEqual(connections(2, 2, 3, 1, 1)['reuse'], 50)
        self.assertEqual(connections(2, 2, 0, 2, 1)['new_per_10k'], 0)
        with self.assertRaises(ValueError):
            connections(2, 2, 1, 3, 1)
        with self.assertRaises(ValueError):
            connections(0, 0, 0, 0, 0)

    def test_units_and_excluding_warmup(self):
        rows = fixture()
        b = arm(rows)[0]
        b['upstream'].update(connections=30, first=15)
        cases = evaluate(rows, 'primary')['cases']
        h = cases['wide']['blocks'][0]['B']
        self.assertEqual((h['new'], h['new_per_s'], h['new_per_10k']), (30, 10, 10))
        self.assertEqual((h['first'], h['first_per_10k'], h['reuse']), (15, 5, 99.95))
        self.assertEqual(h['new_per_call'], .001)
        self.assertEqual(h['mib_s'], 10000/1024)
        self.assertEqual(h['cpu_ms_gib'], 100*2**20/1000)
        d = cases['closed']['blocks'][0]['B']
        self.assertEqual(d['mib_s'], 625)
        self.assertEqual(d['cpu_ms_gib'], 100*2**14/1000)
        self.assertIn('new_per_10k', cases['wide']['absolute_units'])
        self.assertEqual(cases['wide']['changes'][0]['new_per_10k'], 10)

    def test_normalized_accept_investigation_is_block_local(self):
        rows = fixture()
        for i, a in enumerate(arm(rows, 'wide', 'A')):
            update(a, new=30 if i % 2 else 60)
        for b in arm(rows):
            update(b, cpu=90, new=150, rps=20000)
        # At double RPS 150 accepts give 25 per 10k, exactly the AA gap above 15.
        review = evaluate(rows, 'primary')['connection_review']
        self.assertEqual(review['changes'], [10]*4)
        self.assertEqual(review['gaps'], [10]*4)
        self.assertFalse(review['required'])
        for b in arm(rows)[:3]:
            b['upstream']['connections'] += 1
        review = evaluate(rows, 'primary')['connection_review']
        self.assertTrue(review['required'])
        self.assertEqual(review['blocks'], [1, 2, 3])

    def test_m16_reconstruction_from_raw_first_uses(self):
        path = Path(__file__).parent/'results/m16/primary.json'
        rows = [r for r in json.loads(path.read_text())['rows'] if r['job']['case'] == 'wide'
                and r['job']['group'] == 'primary']
        # M16 has first uses only, not TCP accepts. Never label these as M17 accepts.
        changes = []
        for i in range(1, 5):
            by_arm = {'A': [], 'B': []}
            for r in rows:
                if r['job']['block'] == i:
                    m, u = r['metrics'], r['upstream']
                    v = connections(m['ok'], u['calls'], 0, u['connections'], m['seconds'])
                    by_arm[r['job']['variant']].append(v['first_per_10k'])
            a1, a2 = by_arm['A']
            b, = by_arm['B']
            changes.append(100*(2*b/(a1+a2)-1))
        self.assertAlmostEqual(median(changes), 13.61718322)

    def test_strict_gains_and_widths(self):
        rows = fixture()
        for case in PRIMARY:
            for b in arm(rows, case):
                update(b, cpu=95, rps=12000)
        self.assertEqual(evaluate(rows, 'primary')['reasons'], ['cpu_minimum'])
        for b in arm(rows, 'closed')[:2]:
            update(b, cpu=89)
        for b in arm(rows, 'closed')[2:]:
            update(b, cpu=100)
        self.assertFalse(evaluate(rows, 'primary')['passed'])
        update(arm(rows, 'closed')[2], cpu=99)
        result = evaluate(rows, 'primary')
        self.assertEqual(result['qualifiers'], ['closed'])
        self.assertTrue(result['passed'])
        self.assertFalse(result['challenge'])
        for b in arm(rows, 'closed'):
            update(b, cpu=90)
        self.assertTrue(evaluate(rows, 'primary')['challenge'])

    def test_sensitivity_and_variation(self):
        rows = fixture()
        for i, a in enumerate(arm(rows, 'wide', 'A')):
            update(a, cpu=96 if i%2 else 104)
        for b in arm(rows):
            update(b, cpu=92)
        c = evaluate(rows, 'primary')['cases']['wide']
        self.assertEqual(c['aa']['cpu']['median'], 8)
        self.assertFalse(c['gain']['qualified'])
        rows = fixture()
        for b, cost in zip(arm(rows), (90, 90, 112, 99), strict=True):
            update(b, cpu=cost)
        a = arm(rows, 'wide', 'A')
        update(a[-2], cpu=80)
        update(a[-1], cpu=120)
        c = evaluate(rows, 'primary')['cases']['wide']
        self.assertEqual(c['gain']['saving'], 5.5)
        self.assertFalse(c['gain']['sensitivity_ok'])
        self.assertFalse(c['gain']['qualified'])

    def test_independent_guards(self):
        for case, winning in [PRIMARY, PRIMARY[::-1]]:
            rows = fixture()
            for b in arm(rows, winning):
                update(b, cpu=93)
            for b in arm(rows, case):
                update(b, cpu=101, rps=9700, p99=2)
            self.assertEqual(evaluate(rows, 'primary')['reasons'], [case+'_cpu_all'])
            for b in arm(rows, case)[:3]:
                update(b, cpu=104, rps=9699, p99=2.01)
            d = evaluate(rows, 'primary')
            self.assertEqual(d['isolate_case'], case)
            self.assertEqual(set(d['reasons']), {case+s for s in
                             ('_cpu_all', '_cpu_increase', '_rps_loss', '_p99')})

    def test_follow_tickets_regressions_and_reversals(self):
        for variant in 'AB':
            rows = fixture('follow')
            r = arm(rows, 'rate', variant)[0]
            update(r, p99=10, missed=24)
            # Keep p99 ratios below the two-pair guard, since BA is unchanged.
            self.assertTrue(evaluate(rows, 'follow')['passed'])
            update(r, missed=25)
            self.assertIn(variant+'_rate_quality', evaluate(rows, 'follow')['reasons'])
        for case in ('closed', 'h2x1', 'h2x4'):
            rows = fixture('follow')
            a, b = arm(rows, case)
            update(a, cpu=106, rps=9400, p99=2.1)
            update(b, cpu=99, rps=11000, p99=.9)
            d = evaluate(rows, 'follow')
            self.assertTrue(d['passed'])
            self.assertIn('mib_s', d['cases'][case]['reversals'])
            update(b, cpu=105, rps=9500, p99=2)
            self.assertTrue(evaluate(rows, 'follow')['passed'])
            update(b, cpu=105.01, rps=9499, p99=2.01)
            self.assertEqual(set(evaluate(rows, 'follow')['reasons']),
                             {case+s for s in ('_cpu_increase', '_rps_loss', '_p99')})

    def test_reject_bad_windows_histograms_and_retries(self):
        for key in ('bad_merge', 'missing_first', 'retry', 'warmup_retry', 'wrong_total',
                    'wrong_hash', 'no_denominator', 'error', 'bad_cost', 'truncated', 'overlap'):
            rows = fixture()
            r = rows[0]
            if key == 'bad_merge':
                lane = r['metrics']['lanes'][0]
                lane.update(histogram={'2000000':lane['ok']}, p50_ms=2, p95_ms=2, p99_ms=2)
            elif key == 'missing_first':
                del r['upstream']['first']
            elif key == 'retry':
                r['upstream']['h1'] += 1
                r['upstream']['calls'] += 1
            elif key == 'warmup_retry':
                r['warmup_origin']['calls'] += 1
            elif key == 'wrong_total':
                r['metrics']['verified_bytes'] -= 1
            elif key == 'wrong_hash':
                r['warmup']['sha256'] = BODY_HASH[65536]
            elif key == 'no_denominator':
                r['metrics']['ok'] = 0
            elif key == 'error':
                r['metrics']['errors'] = 1
            elif key == 'bad_cost':
                r['cpu_us_per_ok'] = 1
            elif key == 'truncated':
                rows.pop()
            elif key == 'overlap':
                rows[1]['window_ns'] = r['window_ns']
            with self.subTest(key=key):
                d = evaluate(rows, 'primary')
                self.assertFalse(d['valid'])
                self.assertIsNone(d['isolate_case'])

    def test_isolation_cannot_adopt(self):
        for case in PRIMARY:
            rows = fixture('isolate', case)
            self.assertEqual(''.join(r['job']['variant'] for r in rows), 'ABCCBA')
            for r in arm(rows, case, 'C'):
                update(r, cpu=80)
            d = evaluate(rows, 'isolate', case)
            self.assertTrue(d['valid'])
            self.assertFalse(d['passed'])
            self.assertEqual(d['cases'][case]['pairs']['C/A']['median']['cpu'], -20)
            self.assertFalse(evaluate(rows[:-1], 'isolate', case)['valid'])
            self.assertFalse(evaluate(rows[::-1], 'isolate', case)['valid'])
            json.dumps(d, allow_nan=False)
