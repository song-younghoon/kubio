"""Offline integrity checks for the retained M7 samples. No load is generated."""
import json
from pathlib import Path
import unittest

import capacity
import report
import soak
import tls_bench
import tls_report

RESULTS = Path(__file__).resolve().parent / 'results' / 'm7'


def read(stem):
    return json.loads((RESULTS / (stem + '.json')).read_text())


class RecordedTrials(unittest.TestCase):
    def test_provenance(self):
        original = read('tls-formal-before')['executable']['kubio']['sha256']
        changed = read('tls-formal-after')['executable']['kubio']['sha256']
        self.assertEqual(original, read('tls-formal-after')['previous_sha256'])
        self.assertNotEqual(original, changed)
        for path in RESULTS.glob('*.json'):
            with self.subTest(file=path.name):
                data = read(path.stem)
                meta = data.get('meta', data)
                bins = meta.get('executable', meta.get('binaries'))
                self.assertEqual(bins['caddy']['sha256'], report.EXE_SHA)
                self.assertIn(bins['kubio']['sha256'], (original, changed))
                if 'parity' in data:
                    report.verify(data)
                if 'meta' in data:
                    self.assertTrue(capacity.audit(data))
                    self.assertTrue(data['complete'])
                if 'expected_rows' in data:
                    self.assertTrue(data['complete'])
                    self.assertEqual(data['expected_rows'], len(data['rows']))
                    self.assertEqual(tls_bench.summary(data['rows']),data['summary_min_median_max'])
                    if data['profile']:
                        for r in data['rows']:
                            profile = r['profile']
                            self.assertEqual(sum(profile['symbols'].values()),profile['text_samples'])
                    elif not data['reference']:
                        tls_report.series(data)

    def test_soak_and_interruption(self):
        cert = read('https-h1')['certificate_sha256']
        for path in RESULTS.glob('https-*.json'):
            with self.subTest(file=path.name):
                data = read(path.stem)
                self.assertEqual(data['certificate_sha256'], cert)
                if path.stem.endswith('interrupted'):
                    self.assertFalse(data.get('complete'))
                    self.assertEqual(data['rows'], [])
                    rows = data['active']['intervals']
                    self.assertEqual(len(rows),16)
                    for i, row in enumerate(rows):
                        self.assertEqual(row['interval_index'], i)
                        soak.verify(row, 'h2', 600000)
                    continue
                self.assertTrue(data['complete'])
                self.assertEqual(len(data['rows']), 2*data.get('repeats',1))
                for row in data['rows']:
                    self.assertEqual(soak.verify_pool(row,data),row['failed_intervals'])


if __name__ == '__main__':
    unittest.main()
