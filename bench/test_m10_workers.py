"""Distinguish scheduler-wide task counters from observations on HTTP requests."""
import json
import unittest

from run import HERE


class WorkerMetrics(unittest.TestCase):
    def test_m9_runtime_counters_use_all_client_calls(self):
        folder = HERE/'results/m9'
        data = json.loads((folder/'controls-clean.json').read_text())
        cost = json.loads((folder/'cost-clean.json').read_text())['c32']
        rows = [r for r in data['rows'] if r['job']['kind'] == 'profile'
                and r['job']['concurrency'] == 32]
        self.assertEqual(len(rows), 2)
        calls = sum(r['diagnostics']['client_requests'] for r in rows)
        self.assertEqual(calls, sum(r['origin_lifetime']['calls'] for r in rows))
        self.assertGreater(calls, sum(r['metrics']['ok'] for r in rows))
        workers = [w for r in rows for w in r['diagnostics']['workers']]
        self.assertEqual(len(workers), 4)
        for key in ('steals', 'steal_operations'):
            total = sum(w[key] for w in workers)
            self.assertEqual(cost['lifetime'][key], total)
            self.assertAlmostEqual(cost['per_request'][key], total / calls)
        for key in ('voluntary_switches', 'involuntary_switches'):
            self.assertEqual(cost['lifetime'][key], sum(r['profile'][key] for r in rows))
        self.assertEqual(round(cost['per_request']['steals'], 3), 0.970)
        self.assertEqual(round(cost['per_request']['steal_operations'], 3), 0.144)

    def test_primary_handler_worker_transitions(self):
        data = json.loads((HERE/'results/m10/primary.json').read_text())
        self.assertTrue(data['complete'])
        seen = set()
        for row in data['rows']:
            job = row['job']
            if not job['workers']:
                self.assertTrue(all('runtime' not in p for p in row['instances']))
                continue
            seen.add((job['case'], job['variant']))
            expected = {}
            for phase in ('warmup', 'metrics'):
                for peer in row[phase]['sockets']:
                    key = peer['port'], peer['client_port']
                    expected[key] = expected.get(key, 0) + peer['ok']
                    self.assertEqual(peer['errors'], 0)
            self.assertEqual(len(expected), 32)
            for instance in row['instances']:
                runtime = instance['runtime']
                n = runtime['num_workers']
                self.assertEqual(n, 2 if job['variant']=='A' else 1)
                self.assertEqual(len(runtime['workers']), n)
                self.assertEqual(len({w['tid'] for w in runtime['workers']}), n)
                counts = runtime['transitions']
                self.assertEqual(len(counts), n)
                self.assertTrue(all(len(r)==n for r in counts))
                sockets = runtime['sockets']
                for peer in sockets:
                    self.assertFalse(peer['h2'])
                    key = instance['http'], peer['client_port']
                    self.assertEqual(peer['count'], expected.pop(key))
                    self.assertEqual(peer['count'], sum(peer['threads']))
                    self.assertEqual(peer['count'], sum(peer['returned']))
                for i, worker in enumerate(runtime['workers']):
                    self.assertEqual(sum(counts[i]), worker['entered'])
                    self.assertEqual(sum(r[i] for r in counts), worker['returned'])
                    self.assertEqual(worker['entered'], sum(s['threads'][i] for s in sockets))
                    self.assertEqual(worker['returned'], sum(s['returned'][i] for s in sockets))
            self.assertFalse(expected)
        self.assertEqual(seen, {(case, v) for case in ('closed', 'rate') for v in 'AB'})
