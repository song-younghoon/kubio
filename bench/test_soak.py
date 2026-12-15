"""No-network rejection cases for continuous minute accounting."""
from copy import deepcopy
import unittest

from soak import verify_pool


class SoakTest(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(proto='h1', interval_s=60, count=30, rate=10000)
        row = dict(ok=600000, missed=0, errors=0, timeouts=0, planned=600000, seconds=60,
                   tls_version='TLS 1.3', protocol='HTTP/1.1', alpn='http/1.1', p99_ms=2, reused=600000)
        self.sample = dict(intervals=[dict(row,interval_index=i) for i in range(30)],
                           total=dict(row,ok=18000000,reused=18000000,planned=18000000,seconds=1800))

    def test_each_minute(self):
        self.assertEqual(verify_pool(self.sample,self.cfg), [])
        self.sample['intervals'][2]['p99_ms'] = 10.1
        self.assertEqual(verify_pool(self.sample,self.cfg), [3])
        for row in (self.sample['intervals'][0], self.sample['total']):
            row.update(errors=1,timeouts=1,missed=599,ok=row['ok']-600,reused=row['reused']-600)
        self.assertEqual(verify_pool(self.sample,self.cfg), [3])

    def test_corrupt(self):
        for change in [dict(interval_index=2), dict(alpn='h2'), dict(tls_version='TLS 1.2'),
                       dict(errors=1), dict(seconds=55), dict(reused=0)]:
            bad = deepcopy(self.sample)
            bad['intervals'][0].update(change)
            with self.assertRaises(ValueError):
                verify_pool(bad,self.cfg)
        self.sample['intervals'].pop()
        with self.assertRaises(ValueError):
            verify_pool(self.sample,self.cfg)


if __name__ == '__main__':
    unittest.main()
