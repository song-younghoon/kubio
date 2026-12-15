"""Check the retained M16 product, M17 patches, raw evidence and summaries offline."""
import argparse
import csv
import io
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from experiment import digest
from m8 import HERE, work
from m8_report import require
from m15 import sources
from m16_verify import apply, verify as baseline
from m17_history import history
from m17_report import read, replay
from m17_samples import samples


def verify(repo, binary):
    results = HERE/'results/m17'
    prior = baseline(repo, None)
    meta = read(results/'follow.json')['meta']
    arms = meta['sources']
    require(prior['sources'] == sources(repo) == arms['A'] and
            prior['production_sha256'] == meta['production_sha256'], 'M16 product mismatch')
    if binary:
        require(digest(binary) == meta['executable']['A']['sha256'], 'different final build')
    for key, checksum in meta['inputs'].items():
        if key not in ('ca.pem', 'leaf.pem') and not key.startswith(('hyper-1.', 'hyper-util-')):
            require(digest(HERE/key) == checksum, 'changed input '+key)
    for key, checksum in read(results/'design.json')['inputs'].items():
        require(digest(results/key) == checksum, 'changed diagnosis '+key)
    require(history() == read(results/'history.json'), 'history drift')
    with TemporaryDirectory(dir=work()) as tmp:
        root = Path(tmp)
        for key in arms['A']:
            (root/key).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(repo/key, root/key)
        apply(root, results/'candidate.patch')
        require(sources(root) == arms['B'], 'different combined candidate')
        apply(root, results/'candidate.patch', reverse=True)
        require(sources(root) == arms['A'], 'irreversible candidate')
        for part in ('transport', 'checkout'):
            apply(root, results/(part+'.patch'))
        require(sources(root) == arms['B'], 'different split candidate')
        (root/'bench').mkdir()
        for phase, name, patch in [
            ('diag-a-interrupted', 'm17.py', 'controller-pre'),
            ('diag-a-preload', 'm17.py', 'controller-preload'),
            ('diag-a', 'm17_probe.py', 'probe-pre'),
        ]:
            target = root/'bench'/name
            shutil.copyfile(HERE/name, target)
            apply(root, results/(patch+'.patch'))
            raw = read(results/(phase+'.json'))
            require(digest(target) == raw['meta']['inputs'][name] and
                    digest(results/(phase+'-plan.json')) == raw['dry_run'], phase+' recovery')
    for phase in ('diag-a', 'diag-b', 'smoke', 'primary', 'follow'):
        summary = replay(results/(phase+'.json'))
        require(summary == read(results/(phase+'-summary.json')), 'summary drift '+phase)
    require(not summary['eligible_for_review'] and
            summary['performance']['reasons'] == ['closed_rps_loss'], 'decision drift')
    rows = [row for phase in ('primary', 'follow') for row in samples(results/(phase+'.json'))]
    out = io.StringIO()
    writer = csv.DictWriter(out, rows[0], lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)
    require(out.getvalue() == (results/'samples.csv').read_text(), 'sample drift')
    return dict(retained='A', product_sha256=prior['production_sha256'],
                measured={k:meta['executable'][k] for k in 'AB'},
                reasons=summary['performance']['reasons'], proxy_samples=len(rows))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', default=HERE.parent, type=Path)
    parser.add_argument('--binary', type=Path)
    args = parser.parse_args()
    print(json.dumps(verify(args.repo, args.binary), indent=2))
