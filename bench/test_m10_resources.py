"""Offline checks for the M10 shared-window monitor."""
import unittest
from unittest.mock import Mock, patch

import m10_resources as resources


def memory(n):
    return dict(memory_kib=n, pss_kib=n, rss_kib=2*n, fds=n//2)


class ResourceTests(unittest.TestCase):
    def test_scope_excludes_inherited_or_shared_groups(self):
        name = 'kubio-m8-' + 'a'*32 + '.scope'
        with patch.object(resources.Path, 'read_text') as read:
            for group in ('0::/', '0::/user.slice/unrelated.service', '0::/../'+name):
                read.return_value = group
                with self.assertRaises(ValueError):
                    resources._scope(71)
            read.return_value = '0::/user.slice/'+name
            self.assertEqual(resources._scope(71), resources.CGROUP/'user.slice'/name)
            with self.assertRaisesRegex(ValueError, 'separate scope'):
                resources.Monitor(dict(servers=[71], origin=[72], client=[73]), Mock(pid=73))

    def test_cpu_excludes_warmup_and_uses_both_modes(self):
        first = dict(user=1800000, system=200000, usage=2000000, at=42)
        last = dict(user=2000000, system=700000, usage=2700001, at=900000042)
        delta = resources._cpu_delta(first, last)
        self.assertEqual(delta['cpu_s'], .7)
        self.assertEqual(delta['usage_s'], .700001)
        with self.assertRaises(ValueError):
            resources._cpu_delta(first, dict(last, system=1))

    def test_peaks_aggregate_before_maximizing(self):
        peak = {}
        resources._update(peak, [memory(60), memory(12)])
        resources._update(peak, [memory(20), memory(40)])
        self.assertEqual(peak, memory(72))
        resources._update(peak, [dict(memory(24), pss_kib=None), memory(2)])
        self.assertIsNone(peak['pss_kib'])

    def test_both_servers_share_the_memory_limit(self):
        monitor = resources.Monitor.__new__(resources.Monitor)
        monitor.roles = dict(servers=[9,10])
        monitor.members = {9:{9:2}, 10:{10:3}}
        monitor.scopes = {9:'a', 10:'b'}
        monitor.peaks = {9:{}, 10:{}}
        monitor.total = dict(servers={})
        with patch.object(resources, '_memory', return_value=memory(131073)):
            with self.assertRaisesRegex(RuntimeError, 'servers exceeded'):
                monitor._sample()

    def test_rejects_worker_replacement_and_pid_reuse(self):
        for group in ({1:42, 3:12}, {1:42, 2:23}):
            with patch.object(resources, '_members', return_value=group):
                with self.assertRaisesRegex(RuntimeError, 'process replacement'):
                    resources._memory(resources.Path('scope'), {1:42, 2:12})

    def test_thread_windows_match_start_ticks(self):
        old = dict(pid=13, name='thread', start=5, cpu=0, affinity=[0,1],
                   runtime_ns=700, runqueue_ns=100, slices=4, migrations=None,
                   voluntary_switches=5, involuntary_switches=5)
        new = dict(old, cpu=1, runtime_ns=1200, voluntary_switches=9)
        delta = resources._thread_delta({7:old, 9:old}, {7:new, 9:dict(new, start=6)})
        self.assertEqual((delta['threads_started'], delta['threads_exited']), (1, 1))
        thread, = delta['threads']
        self.assertEqual(thread['runtime_ns'], 500)
        self.assertEqual(thread['voluntary_switches'], 4)
        self.assertIsNone(thread['migrations'])


if __name__ == '__main__':
    unittest.main()
