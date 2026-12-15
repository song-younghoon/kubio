"""Offline M11 CPU placement and accounting invariants."""
from pathlib import Path
import unittest
from unittest.mock import patch

import m11_cpu as cpu


class Placement(unittest.TestCase):
    def test_does_not_assume_cpu_numbers_or_all_siblings_allowed(self):
        siblings = {str(i): f'{i%6},{i%6+6}' for i in range(12)}
        self.assertEqual(cpu._placement(set(range(12)), siblings),
                         dict(product=[0,1], origin=[5,4], client=[2,3,8,9]))
        allowed = {2,3,4,5,6,7,8,9}
        self.assertEqual(cpu._placement(allowed, siblings),
                         dict(product=[4,5], origin=[7,6], client=[2,3,8,9]))
        with self.assertRaisesRegex(ValueError, 'six allowed'):
            cpu._placement(allowed-{6}, siblings)
        siblings['8'] = '8'
        with self.assertRaisesRegex(ValueError, 'inconsistent SMT'):
            cpu._placement(allowed, siblings)

    def test_effective_cpuset_and_quota_from_ancestors(self):
        files = {
            cpu.PROC/'567/cgroup':'0::/parent/child',
            cpu.CGROUP/'parent/child/cpu.max':'max 100000',
            cpu.CGROUP/'parent/cpu.max':'150000 100000',
            cpu.CGROUP/'parent/cpuset.cpus.effective':'1-3,5',
            cpu.CGROUP/'cpuset.cpus.effective':'0-7',
        }

        def read(path):
            if path not in files:
                raise FileNotFoundError(path)
            return files[path]

        with patch.object(Path, 'read_text', read):
            result = cpu.limits(567)
        self.assertEqual(result['quota_cpus'], 1.5)
        self.assertEqual(result['cpuset_effective'], [1,2,3,5])
        self.assertEqual([x['path'] for x in result['lineage']], ['/parent/child','/parent','/'])

    def test_host_ticks_and_missing_cpu(self):
        from io import StringIO
        sample = 'cpu  42\ncpu9 10 20 30 40 50 60 70 80 90 100\nintr 123\n'
        with patch.object(Path, 'open', return_value=StringIO(sample)):
            start = cpu.ticks([9])
        self.assertEqual(start, {'9':[10,20,30,40,50,60,70,80]})
        self.assertEqual(cpu.usage(start, {'9':[11,21,31,42,51,61,71,82]}), {'9':70.0})
        with patch.object(Path, 'open', return_value=StringIO(sample)):
            with self.assertRaisesRegex(ValueError, 'missing CPU'):
                cpu.ticks([2,9])
        for invalid in ({}, start, {'9':[0]*8}):
            with self.assertRaises(ValueError):
                cpu.usage(start, invalid)
