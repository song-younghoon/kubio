"""Offline checks for the fixed PGO corpus. Never start servers from discovery."""
import json
from pathlib import Path
import subprocess
import tempfile
import tomllib
import unittest
from unittest.mock import patch

import m19_train as t


def recorded():
    schedule = t.plan()
    return dict(exit_code=0, requests=5165, origin=dict(calls=4372, h1=4372),
                final={'requests_total': 5165, '4xx': 8, '5xx': 0, 'rejected_total': 0,
                       'reload_success_total': 1, 'reload_failure_total': 0},
                jobs=[dict(**j, observed=j['requests'],
                           sessions=j['requests'] if j['fresh_each'] else j['connections'])
                      for j in schedule['jobs']])


class TrainingTests(unittest.TestCase):
    def test_control_socket_precedes_ready(self):
        with patch.object(Path, "is_socket", return_value=True), patch("m19_train.admin") as read:
            read.side_effect = [
                ConnectionRefusedError(),
                '{"ready":0,"generation":0}',
                '{"ready":1,"generation":1}',
                '{"ready":1,"generation":2}',
            ]
            self.assertEqual([t.training_ready(Path(".")) for _ in range(4)],
                             [False, False, True, False])

    def test_holdouts_and_weights(self):
        plan = t.plan()
        self.assertEqual(plan, json.loads(json.dumps(t.plan())))
        self.assertLess(sum(plan['estimate_s'].values()), plan['limit_s'])
        for job in plan['jobs']:
            self.assertLess(job['requests'], plan['requests']/4)
            self.assertNotIn(job['response_bytes'], (2048, 65536))
            self.assertNotIn(job['connections'] * job['streams'], (32, 48, 128))
        self.assertEqual({job['protocol'] for job in plan['jobs']},
                         {'http', 'https', 'h2', 'h3', 'grpc'})

    def test_config_and_echo(self):
        cfg = tomllib.loads(t.config(9000, 9001, 9002, 9003))
        self.assertEqual(cfg['upstream']['rust']['targets'], ['http://127.0.0.1:9002'])
        self.assertEqual(len(cfg['site']), 3)
        self.assertTrue(cfg['server']['http3'])
        for job in t.plan()['jobs']:
            if job['protocol'] in ('http', 'https'):
                path, body, expected = t.exchange(job, job['requests']-1)
                self.assertEqual(len(expected), job['response_bytes'])
                if body:
                    self.assertEqual(expected, b'/api/echo?' + path.split('?')[1].encode()
                                     + b' ' + body)
                    self.assertLessEqual(len(body), 4096)

    def test_reject_incomplete_or_stale_result(self):
        t.validate(recorded())
        for field in ('exit_code', 'requests'):
            result = recorded()
            result[field] += 1
            with self.assertRaises(ValueError):
                t.validate(result)
        for section, field in [('origin', 'calls'), ('final', 'rejected_total')]:
            result = recorded()
            result[section][field] += 1
            with self.assertRaises(ValueError):
                t.validate(result)
        for field in ('observed', 'sessions', 'rounds'):
            result = recorded()
            result['jobs'][0][field] += 1
            with self.assertRaises(ValueError):
                t.validate(result)

    def test_child_timeout_never_succeeds(self):
        with tempfile.TemporaryDirectory() as root, patch('m19_train.subprocess.Popen') as popen:
            child = popen.return_value
            child.poll.return_value = None
            child.wait.side_effect = [subprocess.TimeoutExpired('test', 2), -9]
            with self.assertRaises(subprocess.TimeoutExpired):
                with t.child(['test'], Path(root), {}):
                    pass
            child.terminate.assert_called_once()
            child.kill.assert_called_once()
            self.assertEqual(child.wait.call_count, 2)

    def test_ambient_profile_not_shared(self):
        with patch.dict('m19_train.os.environ', {'LLVM_PROFILE_FILE': '/ambient.profraw'}):
            with self.assertRaisesRegex(ValueError, 'server-only'):
                t.train(Path('I'), Path('.'), Path('origin'),
                        {'LLVM_PROFILE_FILE': '/training.profraw'})
