"""Offline cross-checks on M8 L3. No benchmark traffic."""
import copy
import json
import unittest

from m9_history import M8, compare, extract


class History(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old = extract(M8)

    def test_source_and_reuse(self):
        path = M8.parents[1] / 'm9/m8-summary.json'
        self.assertEqual(self.old, json.loads(path.read_text())['m8'])
        self.assertEqual(len(self.old['groups']), 17)
        for case, expected in [('a1', [96528, 35163, 134681, 44902]),
                               ('h2', [63674, 21253, 38962, 26379]),
                               ('tls-h1', [93151, 34189, 111257, 43686])]:
            values = [self.old['groups'][case+'/'+name] for name in self.old['cfg']['servers']]
            self.assertEqual([round(g['min_median_max']['rps'][1]) for g in values], expected)
        nginx = self.old['groups']['h2/nginx']
        self.assertEqual(nginx['origin_connections'], 221848)
        self.assertAlmostEqual(nginx['origin_reuse_pct'], 100 * (1 - 221848 / 1172597))
        self.assertEqual(round(self.old['direct_over_peak_proxy'], 3), 1.426)

    def test_completed_l3_uses_checkpoint_once(self):
        from datetime import datetime
        folder = M8.parents[1] / 'm9'
        path = folder/'standard.json'
        first = json.loads((folder/'standard-interrupted.json').read_text())
        final = json.loads(path.read_text())
        keep = len(first['rows'])
        self.assertEqual(final['runs'][1]['reused'], keep)
        self.assertEqual(final['meta'], first['meta'])
        self.assertEqual(final['rows'][:keep], first['rows'])
        self.assertEqual(final['interrupted'], [first['pending']])
        self.assertEqual(final['rows'][keep]['job'], first['pending']['job'])
        wall = datetime.fromisoformat(final['updated']) - datetime.fromisoformat(final['runs'][0]['started'])
        self.assertLessEqual(wall.total_seconds(), final['cfg']['time_budget'])
        after = extract(path)
        self.assertEqual(after['hashes']['production'], self.old['hashes']['production'])
        report = dict(m8=self.old, m9=after, **compare(self.old, after))
        self.assertEqual(report, json.loads((folder/'comparison.json').read_text()))

    def test_reject_quick_and_different_conditions(self):
        with self.assertRaises(ValueError):
            extract(M8.with_name('baseline.json'))
        for field, key in [('machine','cpu_sets'), ('cfg','rate'), ('hashes','template/nginx/nginx.conf')]:
            new = copy.deepcopy(self.old)
            new[field][key] = 'changed'
            with self.assertRaises(ValueError):
                compare(self.old, new)

    def test_separate_builds(self):
        new = copy.deepcopy(self.old)
        new['hashes']['binary/kubio'] = '0' * 64
        new['groups']['a1/kubio']['min_median_max']['cpu_us_per_ok'][1] *= 0.95
        result = compare(self.old, new)
        self.assertEqual(result['changed_hashes'], ['binary/kubio'])
        self.assertAlmostEqual(result['median_delta_pct']['a1/kubio']['cpu_us_per_ok'], -5)
        self.assertEqual(result['median_delta_pct']['a1/nginx']['rps'], 0)


if __name__ == '__main__':
    unittest.main()
