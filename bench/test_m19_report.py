"""Offline M19 schedule, raw ledger and strict comparison boundary tests."""
from fractions import Fraction
import json
from pathlib import Path
import unittest

from m19_report import _client, _comparison, _follow, _primary, _quality, _screen, jobs, plan, report
from test_m17_plan import window


def point(cpu=100, rps=100, p99=1, new=0):
    return {k: Fraction(str(v)) for k, v in dict(cpu=cpu, rps=rps, p99=p99, new_per_10k=new,
                                                 unused_per_10k=0, cpu_ms_gib=cpu, mib_s=rps).items()}


def group(values, primary=False, controls=(100, 100)):
    blocks = []
    for x in values:
        b = dict(A=point(sum(controls)/2), X=x)
        if primary:
            b.update(A1=point(controls[0]), A2=point(controls[1]))
        blocks.append(b)
    return dict(blocks=blocks, **_comparison(blocks))


class Rules(unittest.TestCase):
    def test_order(self):
        def names(phase, **kw):
            return ''.join(j['variant'] for j in plan(phase, **kw))

        self.assertEqual(names('screen'), 'ALPLPAPAL')
        self.assertEqual(names('screen', arms='AL'), 'ALLA')
        self.assertEqual(names('screen', arms='AP'), 'APPA')
        self.assertEqual(names('primary'), 'A1A2X'*2+'XA1A2'*4+'A1A2X'*2)
        self.assertEqual([j['case'] for j in plan('primary')[::3]], ['closed', 'wide', 'wide', 'closed']*2)
        self.assertEqual(names('follow'), 'AXXAXAAX'*2)
        self.assertEqual(names('follow', full=True), 'AXXAXAAX'*2+'AXXA'*2)
        self.assertEqual([len(jobs(p, True)) for p in ('screen', 'primary', 'follow')],
                         [10, 26, 25])
        with self.assertRaises(ValueError):
            plan('screen', arms='ALI')

    def test_screen_has_separate_parent_and_baseline(self):
        sizes = dict(A=100, L=110, P=99)
        blocks = [dict(A=point(80), L=point(), P=point(cpu, 97)) for cpu in (98, 98, 101)]
        screen = _screen(blocks, 'ALP', sizes)
        self.assertEqual(screen['selected'], 'P')
        self.assertEqual(screen['pairs']['P/L']['size_pct'], -10)
        self.assertEqual(screen['pairs']['P/L']['median']['cpu'], -2)
        self.assertEqual(screen['pairs']['P/A']['median']['cpu'], 22.5)
        blocks[1]['P'] = point(99, 97)
        self.assertEqual(_screen(blocks, 'ALP', sizes)['selected'], 'L')
        blocks[1]['P'] = blocks[2]['P'] = point(95, 96)
        self.assertEqual(_screen(blocks, 'ALP', sizes)['selected'], 'L')
        self.assertEqual(_screen(blocks[:2], 'AP', sizes)['selected'], 'P')

    def test_gain_must_clear_aa_floor_consistency_and_controls(self):
        def check(xs, controls=(100, 100)):
            c = group(xs, True, controls)
            return _primary({'closed': c})

        for v in (point(cpu=97), point(rps=105)):
            self.assertEqual(check([v]*4), ['no_primary_gain'])
        self.assertFalse(check([point(cpu=96)]*4))
        self.assertFalse(check([point(rps=106)]*3+[point()]))
        self.assertEqual(check([point(rps=115)]*2+[point()]*2), ['no_primary_gain'])
        self.assertEqual(check([point(cpu=96)]*4, (98, 102)), ['no_primary_gain'])
        # One unusually low A1 changes its median directional verdict, not the AA median.
        c = group([point(cpu=90)]*3+[point(cpu=111)], True)
        c['blocks'][0].update(A1=point(80), A2=point(120))
        c.update(_comparison(c['blocks']))
        self.assertEqual(_primary({'wide': c}), ['no_primary_gain'])
        self.assertFalse(c['gains']['cpu']['consistent'])

    def test_guards_at_either_width_and_zero_accept_base(self):
        good = group([point(cpu=96)]*4, True)
        bad = group([point(cpu=103, rps=97, p99=2)]*4, True)
        self.assertFalse(_primary(dict(closed=good, wide=bad)))
        bad = group([point(cpu=104, rps=96, p99=2.1, new=1)]*3+[point()], True)
        self.assertEqual(set(_primary(dict(closed=good, wide=bad))),
                         {'wide_cpu_regression', 'wide_rps_regression', 'wide_p99_review', 'wide_accept_review'})
        self.assertIn('new_per_10k', bad['absolute_units'])
        self.assertEqual(bad['connections']['blocks'], [1, 2, 3])
        self.assertIsNone(bad['connections']['saving_pct'])

    def test_follow_majority_per_metric_and_quality(self):
        c = group([point(106, 95, 2), point(106, 94, 3.1), point(105, 94, 3), point(105, 95, 2)])
        self.assertFalse(_follow({'closed': c}, []))
        self.assertEqual(c['triple_spikes'], [2])
        self.assertEqual(c['regressions'], dict(cpu=2, rps=2, p99=2))
        c = group([point(106, 94, 3)]*3+[point()])
        rate = group([point(106), point(106)])
        rows = [dict(slo=False, job=dict(variant='A', block=2))]
        self.assertEqual(set(_follow(dict(h2x1=c, rate=rate), rows)),
                         {'h2x1_cpu_regression', 'h2x1_rps_regression', 'h2x1_p99_regression',
                          'rate_cpu_regression', 'rate_quality_A_2'})


class Ledgers(unittest.TestCase):
    def test_half_second_rate_and_slo_boundary(self):
        warm = window('rate', 1024, 0.5, 12000)
        warm['planned'] = 6000
        warm['missed'] = 0
        self.assertEqual(len(_client(warm, 'rate', .5, [9090]*2)), 32)
        self.assertFalse(_quality(warm))
        score = window('rate', 1024, 2, 12000, p99=10, missed=24)
        self.assertTrue(_quality(score))
        self.assertFalse(_quality(dict(score, errors=1)))
        self.assertFalse(_quality(dict(score, p99_ms=10.001)))

    def test_screen_lanes(self):
        m = window('closed', 1024, 1, 4800)
        m['client_connections'] = 48
        for i in range(16):
            m['sockets'].append(dict(m['sockets'][i], client_port=5000+i, lane=i % 2))
        for sock in m['sockets']:
            sock.update(ok=100, reused=100)
        self.assertEqual(len(_client(m, 'screen', 1, [9090]*2)), 48)
        m['sockets'][0]['dials'] += 1
        with self.assertRaises(ValueError):
            _client(m, 'screen', 1, [9090]*2)

    def test_socket_counts_and_verified_stream_peaks(self):
        m = window('h2x1', 1024, 0.5, 12000)
        self.assertEqual(len(_client(m, 'h2x1', 0.5, [9090]*2)), 1)
        m['sockets'][0]['peak'] = 31
        with self.assertRaises(ValueError):
            _client(m, 'h2x1', 0.5, [9090]*2)
        with self.assertRaises(ValueError):
            _client(window('closed', 1024, 1, 12000), 'screen', 1, [9090]*2)

    def test_replay_m18_layout_and_detect_tampering(self):
        # Historical controls use the same schedule but have no A1/A2 aliases.
        # This is an audit fixture only. Never feed it to the M19 controller.
        data = json.loads((Path(__file__).parent/'results/m18/primary.json').read_text())
        exe = data['meta']['executable']
        exe['A1'] = exe['A2'] = exe['A']
        exe['L'] = exe['X']
        controls = iter(['A1', 'A2']*8)
        for row in data['rows']:
            if row['job']['variant'] == 'A':
                row['binary'] = row['job']['variant'] = next(controls)
        data['cfg']['jobs'] = [r['job'] for r in data['rows']]
        result = report(data)
        json.dumps(result, allow_nan=False)
        self.assertAlmostEqual(result['cases']['wide']['median']['cpu'], -5.34855, places=4)
        self.assertAlmostEqual(result['cases']['closed']['aa']['rps']['median'], 8.67, places=2)
        row = data['rows'][2]
        for table, key, value in [(row['processes'][0], 'sha256', exe['X']['sha256']),
                                  (row['warmup'], 'seconds', .5),
                                  (row['metrics'], 'verified_bytes', 0),
                                  (row['metrics'], 'p99_ms', 22),
                                  (row['upstream'], 'connections', 998),
                                  (row, 'cpu_us_per_ok', 1),
                                  (data, 'elapsed_s', 136)]:
            old, table[key] = table[key], value
            with self.assertRaises(ValueError):
                report(data)
            table[key] = old
        data['rows'].pop()
        with self.assertRaises(ValueError):
            report(data)


if __name__ == '__main__':
    unittest.main()
