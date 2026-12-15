"""Cross-check archived M17 ledgers and reject corrupted measurements offline."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from m17_report import check, ledger, replay
from m17_samples import samples


ROOT = Path(__file__).resolve().parent/'results/m17'


class Replay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = json.loads((ROOT/'primary.json').read_text())
        cls.row = cls.raw['rows'][2]

    def test_separate_warmup_and_boundary_counts(self):
        r = self.row
        n = r['metrics']['ok']
        self.assertGreater(r['warmup']['ok'], 0)
        b, a = [r['origin_events'][k]['stats'] for k in ('before', 'after')]
        self.assertGreater(b['accepted'], 0)
        line = next(samples(ROOT/'primary.json'))
        self.assertEqual(line['ok'], n)
        self.assertEqual(line['new'], a['accepted']-b['accepted'])
        self.assertEqual(line['first'], a['connections']-b['connections'])
        self.assertNotEqual(line['first'], line['new'])
        self.assertAlmostEqual(line['new_per_10k'], line['new']*10000/n, places=5)
        self.assertEqual(line['reused']+line['first'], line['origin_calls'])

    def test_verified_gib_cost(self):
        for line in samples(ROOT/'primary.json'):
            self.assertEqual(line['verified_bytes'], line['ok']*line['body_bytes'])
            cpu = (line['user_us']+line['system_us'])*line['ok']/1000
            self.assertAlmostEqual(line['cpu_ms_gib'], cpu*2**30/line['verified_bytes'], delta=.002)

    def test_snapshot_excludes_window_or_contains_retry(self):
        for key in ['time', 'retry', 'incomplete', 'histogram']:
            with self.subTest(key=key), self.assertRaises(ValueError):
                r = deepcopy(self.row)
                if key == 'time':
                    r['origin_events']['before']['end_ns'] = r['window_ns']['sent']+1
                if key == 'retry':
                    for field in ('calls', 'h1'):
                        r['origin_events']['after']['stats'][field] += 1
                        r['upstream'][field] += 1
                if key == 'incomplete':
                    r['metrics']['verified_bytes'] -= 1
                if key == 'histogram':
                    r['metrics']['lanes'][0]['histogram'].popitem()
                ledger(r, 3, 1024)

    def test_reject_instrumented_or_saturated_score(self):
        for mode in ('probe', 'origin', 'client'):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                r = deepcopy(self.row)
                if mode == 'probe':
                    r['instances'][0]['after']['m17_checkout'] = 0
                else:
                    r['resources'][mode][0]['cpu_s'] = 15
                check(r, self.raw['meta'], 'primary')

    def test_follow_blocks_release(self):
        result = replay(ROOT/'follow.json')
        self.assertFalse(result['eligible_for_review'])
        self.assertEqual(result['performance']['reasons'], ['closed_rps_loss'])


if __name__ == '__main__':
    unittest.main()
