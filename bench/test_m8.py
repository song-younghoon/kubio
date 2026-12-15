"""M8 launch, budgeting and restart checks. No products or load generator required."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import os
from pathlib import Path
import runpy
import select
import time
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

import experiment
import m8_server
import plan
import run
import scope


class Comparison(unittest.TestCase):
    def test_supported_and_deferred(self):
        self.assertEqual(scope.PRODUCTS, ('kubio', 'caddy', 'nginx', 'traefik'))
        for name in scope.PRODUCTS:
            for case in ('a1', 'rate', 'h2', 'tls-h1'):
                self.assertEqual(scope.support(name, case), '실행 가능')
            self.assertEqual(scope.support(name, 'A3'), '환경상 미실행')
        self.assertTrue(scope.support('traefik', 'C').startswith('미지원'))
        self.assertEqual(scope.support('nginx', 'C'), '환경상 미실행')
        for args in [('unknown', 'a1'), ('kubio', 'unknown')]:
            with self.assertRaises(ValueError):
                scope.support(*args)

    def test_legacy_rejects_unrecognized_products_before_network(self):
        with patch('socket.socket', side_effect=AssertionError):
            for name in ('unknown', 'nginx', 'traefik'):
                with self.assertRaises(ValueError):
                    run.parity(0, name)
                with self.assertRaises(ValueError), run.serve(name, None, None):
                    self.fail('unexpected legacy server')

    def test_legacy_flags_and_resume_do_not_enable_extended(self):
        for flag in ('formal', 'continuous'):
            parser = argparse.ArgumentParser()
            parser.add_argument('--' + flag, action='store_true')
            parser.add_argument('--resume', action='store_true')
            with patch.object(sys, 'argv', ['bench', '--resume', '--' + flag]), \
                    redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                scope.guard(parser, flag)
            self.assertEqual(error.exception.code, 2)

    def test_dry_run_has_no_side_effects(self):
        script = str(run.HERE / 'm8.py')
        output = StringIO()
        with patch.object(sys, 'argv', [script, '--dry-run']), redirect_stdout(output), \
                patch('socket.socket', side_effect=AssertionError), \
                patch('subprocess.Popen', side_effect=AssertionError):
            runpy.run_path(script, run_name='__main__')
        self.assertIn('quick 10 samples', output.getvalue())
        for name in scope.PRODUCTS:
            self.assertIn(name, output.getvalue())

    def test_budget_includes_all_jobs_and_overhead(self):
        for options in ('--time-budget 181', '--profile smoke --time-budget 31',
                        '--profile standard --time-budget 601', '--duration 6',
                        '--repeat 3', '--warmup 0', '--servers kubio kubio',
                        '--phase origins --time-budget 48',
                        '--profile standard --cases a1 rate h2 tls-h1 big'):
            with self.subTest(options=options), redirect_stdout(StringIO()), \
                    redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                plan.parse(['--dry-run', *options.split()])
            self.assertEqual(error.exception.code, 2)

    def test_order_and_direct_controls(self):
        with redirect_stdout(StringIO()):
            cfg = plan.parse(['--dry-run', '--profile', 'standard'])[0]
            origins = plan.parse(['--dry-run', '--phase', 'origins'])[0]
            trial = plan.parse(['--dry-run', '--phase', 'trial'])[0]
        jobs = list(plan.matrix(cfg))
        self.assertEqual(len(jobs), 39)
        for i in range(3):
            block = [j for j in jobs if j['repeat'] == i]
            self.assertEqual(block[0]['product'], 'direct')
            for case in ('a1', 'rate', 'h2'):
                self.assertEqual([j['product'] for j in block[1:] if j['case'] == case],
                                 cfg['servers'][i:] + cfg['servers'][:i])
        pairs = [(j['backend'], j['backend_cpus']) for j in plan.matrix(origins)]
        first = [('go', 1), ('rust', 1), ('go', 2), ('rust', 2)]
        self.assertEqual(pairs, first + first[::-1])
        self.assertEqual([j['product'] for j in plan.matrix(trial)],
                         ['baseline', 'kubio', 'kubio', 'baseline'])

    def test_resume_rejects_build_config_or_profile_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'partial.json'
            expected = dict(schema='m8', cfg=dict(profile='quick', backend_cpus=[2]),
                            meta=dict(executable={'kubio': {'sha256': 'original'}},
                                      versions={'nginx': 'v1'},
                                      templates={'nginx': {'nginx.conf': 'original'}}))
            partial = experiment.restore(output, expected, False)
            partial['pending'] = dict(error='deadline')
            experiment.checkpoint(output, partial)
            self.assertEqual(experiment.restore(output, expected, True), partial)
            with self.assertRaises(FileExistsError):
                experiment.restore(output, expected, False)
            for path in ('cfg.profile', 'cfg.backend_cpus', 'meta.executable.kubio.sha256',
                         'meta.versions.nginx', 'meta.templates.nginx'):
                node = changed = deepcopy(expected)
                *keys, key = path.split('.')
                for k in keys:
                    node = node[k]
                node[key] = 'changed'
                with self.subTest(path=path), self.assertRaises(ValueError):
                    experiment.restore(output, changed, True)

    def test_failed_run_releases_worker_and_port(self):
        # Only the worker owns the socket. It outlives a TERM sent to the leader.
        program = """
import os, signal, socket
if os.fork():
    signal.pause()
else:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.alarm(5)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        print(os.getpid(), listener.getsockname()[1], flush=True)
        signal.pause()
"""
        cpus = [min(os.sched_getaffinity(0))]
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, 'forced failure'):
                cmd = [sys.executable, '-c', program]
                with m8_server.process(cmd, Path(tmp), cpus, False) as leader:
                    self.assertTrue(select.select([leader.stdout], [], [], 2)[0])
                    worker, port = map(int, leader.stdout.readline().split())
                    self.assertEqual(os.getpgid(worker), leader.pid)
                    self.assertEqual(m8_server.observe(worker, cpus, False)['cpus'], cpus)
                    raise RuntimeError('forced failure')
            self.assertIsNotNone(leader.poll())
            for _ in range(100):
                try:
                    state = Path(f'/proc/{worker}/stat').read_text().rsplit(')',1)[1].split()[0]
                except FileNotFoundError:
                    break
                if state == 'Z':
                    break
                time.sleep(.01)
            else:
                self.fail('worker survived cleanup')
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', port))


if __name__ == '__main__':
    unittest.main()
