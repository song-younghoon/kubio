"""Offline integrity checks for the instrumented NGINX experiment."""
from pathlib import Path
import json
import unittest

from m9_h2 import distribution, instrument


class H2Distribution(unittest.TestCase):
    def test_idle_worker_and_per_socket_counts(self):
        lines = ['7 4 56000 h2 200', '7 4 56000 h2 200', '7 5 56001 h2 200']
        observed = distribution(lines, ['7', '9'], 3)
        self.assertEqual(observed['worker_requests'], {'7': 3, '9': 0})
        self.assertEqual(observed['client_connections'], 2)
        self.assertEqual([item['count'] for item in observed['completed_streams']], [2, 1])
        for unexpected in (['10 5 56000 h2 200'], ['7 4 56000 h2 502'], []):
            with self.assertRaises(ValueError):
                distribution(unexpected, ['7', '9'], 1)

    def test_only_upstream_idle_size_changes(self):
        raw = Path(__file__).parent/'results/m8/standard.json'
        base = json.loads(raw.read_text())['meta']['templates']['nginx']['nginx.conf']
        a, b = instrument(base, 16), instrument(base, 32)
        self.assertNotEqual(a, b)
        self.assertEqual(a.replace('keepalive 16;', 'keepalive 32;'), b)
        with self.assertRaises(ValueError):
            instrument(b, 32)
