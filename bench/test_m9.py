"""Regression checks on the diagnostic that exposed unused successful dials."""
import json
import unittest

import m9
from run import HERE


class Controls(unittest.TestCase):
    def test_uninterrupted_control(self):
        from datetime import datetime
        from m9_cost import control_cost
        from m9_pairs import read_controls, summary
        folder = HERE/'results/m9'
        path = folder/'controls-clean.json'
        data = read_controls(path)
        self.assertNotIn('resume', data)
        wall = datetime.fromisoformat(data['updated']) - datetime.fromisoformat(data['started_utc'])
        self.assertLessEqual(wall.total_seconds(), data['cfg']['time_budget'])
        self.assertEqual(summary(data), json.loads((folder/'noise-clean.json').read_text()))
        self.assertEqual(control_cost(path), json.loads((folder/'cost-clean.json').read_text()))
        for trial in ('trial', 'timer-trial'):
            summary(data, json.loads((folder/(trial+'.json')).read_text()))

    def test_dials_are_not_data_connections(self):
        run = json.loads((HERE/'results/m9/controls-interrupted.json').read_text())
        row = run['pending']
        self.assertGreater(row['diagnostics']['dial_successes'], row['origin_lifetime']['connections'])
        m9.check_diagnostics(row)
        row['diagnostics']['dial_successes'] = 0
        with self.assertRaises(AssertionError):
            m9.check_diagnostics(row)

    def test_control_removes_origin(self):
        import tomllib
        meta = json.loads((HERE/'results/m9/controls.json').read_text())['meta']
        text = m9.local_config(meta['templates']['kubio']['kubio.toml'])
        self.assertEqual(text, meta['templates']['local']['kubio.toml'])
        cfg = tomllib.loads(text)
        self.assertNotIn('upstream', cfg)
        self.assertEqual(cfg['site'][0]['route'], [
            dict(path_prefix='/api', respond=dict(status=200, body=m9.m8.DATA.decode()))])

    def test_matched_profiles(self):
        import m9_cost
        folder = HERE/'results/m9'
        for timer in (False, True):
            report = m9_cost.report(folder, timer)
            self.assertEqual(report, json.loads((folder/('timer-cost.json' if timer else 'cost.json')).read_text()))
            self.assertGreater(report['c32']['lifetime']['client_requests'], 0)

    def test_h2_diagnostics(self):
        from m9_h2 import LIMITS
        elapsed = 0
        for product, expected in [('nginx', list(LIMITS)), ('kubio',[None, None])]:
            data = json.loads((HERE/f'results/m9/{product}-h2.json').read_text())
            self.assertTrue(data['complete'])
            self.assertEqual([r.get('idle_per_worker') for r in data['rows']], expected)
            elapsed += data['elapsed_s']
            for row in data['rows']:
                dist, origin, metrics = row['distribution'], row['upstream'], row['metrics']
                self.assertEqual(metrics['alpn'], 'h2')
                self.assertEqual(metrics['errors'] + metrics['missed'], 0)
                self.assertEqual(origin['calls'], origin['h1'])
                self.assertEqual(row['origin_reuse'], 1 - origin['connections']/origin['calls'])
                self.assertGreaterEqual(origin['calls'], metrics['ok'])
                if product == 'kubio':
                    sockets = dist['sockets']
                    workers = dist['worker_requests']
                    self.assertEqual(workers, [sum(s['threads'][i] for s in sockets) for i in range(2)])
                else:
                    sockets = dist['completed_streams']
                    workers = dist['worker_requests'].values()
                    for pid,n in dist['worker_requests'].items():
                        self.assertEqual(n, sum(s['count'] for s in sockets if s['pid']==pid))
                self.assertEqual(len(workers), 2)
                self.assertEqual(sum(workers), origin['calls'])
                self.assertEqual(len(sockets), dist['client_connections'])
                self.assertEqual(sum(s['count'] for s in sockets), origin['calls'])
        self.assertLessEqual(elapsed, 180)
