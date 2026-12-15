"""Offline M16 verification. Supply a checkout at the adopted revision (B)."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from experiment import digest
from m8 import HERE, work
from m8_report import require
from m15 import sources
from m16_drain import validate
from m16_report import replay


def apply(root, patch, reverse=False):
    subprocess.run(['git', 'apply', '--no-index', *(['--reverse'] if reverse else []),
                    patch.resolve()], cwd=root, check=True)


def verify(repo, binary):
    results = HERE/'results/m16'
    last = results/'follow.json'
    meta = json.loads(last.read_text())['meta']
    arms = meta['sources']
    require(replay(last)['eligible_for_review'], 'branch or numerical gates failed')
    require(sources(repo) == arms['B'], 'checkout differs from measured B')
    if binary:
        require(digest(binary) == meta['executable']['B']['sha256'], 'different release binary')
    for phase in ('drain', 'retention'):
        record = json.loads((results/(phase+'.json')).read_text())
        plan = json.loads((results/(phase+'-plan.json')).read_text())
        require(record['plan'] == plan and record['passed'] and validate(record) and
                plan['binaries'] == {k:meta['executable'][k]['sha256'] for k in 'AB'},
                'different resource test binary or drain failure')
    with TemporaryDirectory(dir=work()) as tmp:
        root = Path(tmp)
        for path in arms['B']:
            (root/path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(repo/path, root/path)
        apply(root, results/'candidate.patch', reverse=True)
        require(sources(root) == arms['A'], 'reverse patch differs from A')
        for patch in ('route', 'forward', 'body'):
            apply(root, results/(patch+'.patch'))
        require(sources(root) == arms['B'], 'split patches differ from B')
        (root/'bench').mkdir()
        for script, patch, expected in [
            ('m16_probe.py', 'probe-pre.patch',
             json.loads((results/'profile-a-plan.json').read_text())['inputs']['m16_probe.py']),
            ('m16_drain.py', 'drain-pre.patch',
             json.loads((results/'drain-plan.json').read_text())['script'])
        ]:
            path = root/'bench'/script
            shutil.copyfile(HERE/script, path)
            apply(root, results/patch)
            require(digest(path) == expected, 'old script did not match '+script)

    changes = [key for key in arms['B'] if arms['A'].get(key) != arms['B'][key]]
    paths = [repo/'Cargo.toml', repo/'Cargo.lock', *sorted((repo/'src').rglob('*.rs'))]
    fingerprint = hashlib.sha256(b''.join(p.read_bytes() for p in paths)).hexdigest()
    return dict(changes=changes, sources=arms['B'], release=meta['executable']['B'],
                production_sha256=fingerprint)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', default=HERE.parent, type=Path)
    parser.add_argument('--binary', type=Path)
    args = parser.parse_args()
    print(json.dumps(verify(args.repo, args.binary), indent=2))
