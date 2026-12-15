"""Offline checks against real four-product responses and samples."""
import json
from pathlib import Path
import unittest

from m8_report import audit
from scope import PRODUCTS

RESULTS = Path(__file__).resolve().parent/'results/m8'


def read(name):
    return json.loads((RESULTS/(name+'.json')).read_text())


class Audit(unittest.TestCase):
    def test_products_and_backends(self):
        parity = read('parity')
        audit(parity)
        self.assertEqual([r['job']['product'] for r in parity['rows'][1:]],list(PRODUCTS))
        direct = read('origins')
        audit(direct)
        self.assertTrue(all(r['parity']==direct['rows'][0]['parity'] for r in direct['rows']))

    def test_bad_rows(self):
        for kind in ('duplicate','missing','permuted','unfinished','cpu','worker','response'):
            data = read('baseline')
            rows = data['rows']
            audit(data)
            nginx = next(r for r in rows if r['job']['product']=='nginx')
            if kind=='duplicate':
                rows.append(rows[-1])
            elif kind=='missing':
                rows.pop()
            elif kind=='permuted':
                rows[0],rows[1] = rows[1],rows[0]
            elif kind=='unfinished':
                data['complete'] = False
            elif kind=='cpu':
                nginx['metrics']['server']['cpu_s'] = 0
            elif kind=='worker':
                nginx['metrics']['server']['processes'] = 1
            else:
                nginx['parity'][0]['origin_calls'] = 2
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                audit(data)

    def test_resume_only_completed_prefix_and_preserve_interrupted_job(self):
        from contextlib import redirect_stdout
        from io import StringIO
        import os
        import signal
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import m8
        from m8_report import coverage

        data = read('restored')
        cfg = data['cfg']
        # Inject an interrupted last job. Use recorded parity to avoid sending traffic.
        last = data['rows'].pop()
        data.update(pending=dict(job=last['job'], error='deadline'), complete=False)
        self.assertEqual(coverage(data)['traefik']['a1'], '검증 실패')
        def finish(folder, config, row, binaries, scoped, sampler):
            self.assertEqual(row['job'],last['job'])
            row.update(last)
        previous = signal.getsignal(signal.SIGALRM)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        with TemporaryDirectory() as tmp, patch.dict(os.environ, KUBIO_WORK=tmp), \
                patch.object(m8, 'preflight', return_value=(data['meta'],{})), \
                patch.object(m8, 'execute', side_effect=finish) as execute, redirect_stdout(StringIO()):
            file = Path(tmp)/'checkpoint.json'
            file.write_text(json.dumps(data))
            m8.cycle(cfg,file,True)
            execute.assert_called_once()
            resumed = json.loads(file.read_text())
            audit(resumed)
            self.assertEqual(resumed['runs'][-1]['reused'],4)
            self.assertEqual(resumed['interrupted'],[data['pending']])
            self.assertGreater(resumed['elapsed_s'],data['elapsed_s'])

    def test_preserved_builds_and_four_way_results(self):
        baseline, trial, standard = [read(name) for name in ('baseline','trial','standard')]
        for run in (baseline,trial,standard):
            audit(run)
        old = baseline['meta']['executable']
        self.assertEqual(standard['meta']['executable'],old)
        self.assertEqual(trial['meta']['executable']['baseline'],old['kubio'])
        self.assertEqual(standard['meta']['templates'],baseline['meta']['templates'])
        self.assertEqual(standard['meta']['inputs']['leaf.pem'],trial['meta']['inputs']['leaf.pem'])
        self.assertEqual(standard['cfg']['repeat'],3)
        for row in standard['rows']:
            self.assertEqual(row['client_info']['cpus'],standard['meta']['cpu_sets']['client'])
            if row['job']['rate']:
                self.assertEqual(row['metrics']['planned'],standard['cfg']['rate']*standard['cfg']['duration'])
