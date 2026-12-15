"""Regression checks for matrix validation and crash-safe resume."""
from contextlib import redirect_stdout
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from experiment import checkpoint, passed, restore
from report import combined, report, verify
from run import HERE, summary


def fixture(name):
    return json.loads((HERE/'results'/f'{name}.json').read_text())


class ReportTest(unittest.TestCase):
    def test_legacy(self):
        formal, groups, _ = verify(fixture('formal'))
        self.assertTrue(formal)
        self.assertEqual(sum(r['ok'] for rs in groups.values() for r in rs), 158320522)
        buf = io.StringIO()
        with redirect_stdout(buf):
            report(fixture('quick'))
        self.assertIn('비단조', buf.getvalue())
        self.assertIn('proxy caddy 최고 통과 5000 최초 실패 10000', buf.getvalue())

    def test_missing_complete_group_or_duplicate(self):
        for name in ('formal','quick'):
            for kind in ('group','row','duplicate','order'):
                data = fixture(name)
                rows = data['rows']
                if kind == 'group':
                    rows[:] = [r for r in rows if (r['server'],r['case'],r['rate']) !=
                               ('kubio','proxy', 20000 if name=='quick' else 0)]
                elif kind == 'row':
                    rows.pop()
                elif kind == 'duplicate':
                    rows.append(rows[-1])
                else:
                    rows[1], rows[2] = rows[2], rows[1]
                data['summary_min_median_max'] = summary(rows)
                with self.assertRaises(ValueError):
                    verify(data)

    def test_cross_run_boundaries(self):
        runs = [fixture('m7/'+name) for name in ('sustained','static-refine','proxy-refine')]
        buf = io.StringIO()
        with redirect_stdout(buf):
            combined(runs)
            self.assertIn('proxy kubio 최고 통과 20000 최초 실패 25000',buf.getvalue())
            self.assertIn('static caddy 최고 통과 20000 최초 실패 25000',buf.getvalue())
            with self.assertRaises(ValueError):
                combined(runs + runs)
            runs[1]['affinity'] = [2,3]
            with self.assertRaises(ValueError):
                combined(runs)

    def test_modern_manifest(self):
        data = fixture('m7/sustained')
        data['complete'] = False
        with self.assertRaises(ValueError):
            verify(data)
        data['complete'] = True
        data['rows'] = [r for r in data['rows'] if r['rate'] != 16000]
        data['summary_min_median_max'] = summary(data['rows'])
        with self.assertRaises(ValueError):
            verify(data)

    def test_exact_budget(self):
        r = dict(ok=999, timeouts=1, errors=1, missed=0, p99_ms=10)
        self.assertTrue(passed(r, 1000))
        self.assertFalse(passed(dict(r, p99_ms=10.001), 1000))
        self.assertFalse(passed(dict(r, missed=1), 1000))
        data = fixture('quick')
        data['rows'][-1]['missed'] += 1
        data['summary_min_median_max'] = summary(data['rows'])
        with self.assertRaises(ValueError):
            verify(data)

    def test_checkpoint(self):
        with TemporaryDirectory() as d:
            path = Path(d)/'out.json'
            data = restore(path, dict(rates=[1]), False)
            data['rows'].append(1)
            checkpoint(path, data)
            self.assertEqual(restore(path,dict(rates=[1]),True),data)
            with self.assertRaises(FileExistsError):
                restore(path,dict(rates=[1]),False)
            with self.assertRaises(ValueError):
                restore(path,dict(rates=[2]),True)


if __name__ == '__main__':
    unittest.main()
