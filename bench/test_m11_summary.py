"""Direction, denominators and screening are independent of the live outcome."""
import json
import unittest

from experiment import digest
from m11_summary import pairs, qualify, summary
from run import HERE


def synthetic(gains, aa=2, cpu=0):
    rows=[]
    for seq,gain in zip(('AA','AB','BA','BA','AB'),[aa,*gains],strict=True):
        for i,v in enumerate(seq):
            b = v=='B' or (seq=='AA' and i==1)
            rows.append(dict(job=dict(case='closed',order=seq,variant=v,workers=False),
                             metrics=dict(rps=100+(gain if b else 0),p99_ms=1),
                             cpu_us_per_ok=50+(cpu if b else 0)))
    return pairs(rows,'closed','A','B')


class Decisions(unittest.TestCase):
    def test_preserved_cycles_and_historical_binaries(self):
        folder = HERE/'results/m11'
        ref = json.loads((folder/'reference.json').read_text())
        previous = folder.parent/'m10/standard.json'
        self.assertTrue(ref['usable_as_historical_baseline'])
        self.assertEqual(ref['sha256'],digest(previous))
        self.assertEqual(ref['executable'], json.loads(previous.read_text())['meta']['executable'])
        primary = json.loads((folder/'primary.json').read_text())
        for phase in ('primary', 'structure'):
            data = json.loads((folder/(phase+'.json')).read_text())
            self.assertEqual(data['meta'],primary['meta'])
            self.assertEqual(summary(data), json.loads((folder/(phase+'-summary.json')).read_text()))
            self.assertEqual(data['meta']['production_sha256'],ref['production'])
            for key in ('kubio','rust'):
                self.assertEqual(data['meta']['executable'][key],ref['executable'][key])

    def test_direction(self):
        sample=synthetic([11,6,9,-1])
        self.assertEqual([round(d['rps']) for d in sample['deltas']],[11,6,9,-1])
        self.assertAlmostEqual(sample['summary']['rps']['median'],7.5)
        self.assertAlmostEqual(sample['by_order']['BA']['rps']['median'],7.5)
        self.assertAlmostEqual(sample['aa']['rps'],2)
        self.assertTrue(qualify(sample,sample,0)['promising'])

    def test_reject_noise_inconsistent_or_regressed(self):
        base=synthetic([8,8,8,8])
        for trial in (synthetic([3,3,3,3]),synthetic([5,10,12,-9]),
                      synthetic([8,8,8,8],aa=10),synthetic([8,8,8,8],cpu=1)):
            self.assertFalse(qualify(trial,base,0)['promising'])
        self.assertFalse(qualify(base,base,2)['promising'])
        base['deltas'].pop()
        self.assertFalse(qualify(base,base,0)['sufficient'])
