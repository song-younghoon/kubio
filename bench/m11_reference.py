"""Check whether the preserved M10 standard comparison is still a usable reference."""
import argparse
import json
from pathlib import Path
import tempfile

from experiment import digest
from m8 import HERE, preflight, work
from m8_report import require
from m9_history import extract
from m11_cpu import topology
from run import sha


def verify():
    base = HERE/'results/m10'
    path = base/'standard.json'
    prior = extract(path)
    require(digest(path)+'  standard.json' in (base/'SHA256SUMS').read_text().splitlines(), 'M10 SHA')
    require(prior == json.loads((base/'comparison.json').read_text())['m10'], 'M10 history')
    previous = json.loads(path.read_text())['meta']
    layout = topology()
    with tempfile.TemporaryDirectory(dir=work()) as folder:
        current, _ = preflight(prior['cfg'], Path(folder))
    require(all(layout[k]==v for k,v in current['cpu_sets'].items()), 'M10 layout unavailable')
    keys = [*prior['machine'], 'executable','production_sha256','templates','rust','go','python','openssl']
    changed = [key for key in keys if previous[key] != current[key]]
    a, b = previous['inputs'],current['inputs']
    diff = sorted(k for k in a.keys()|b.keys() if a.get(k)!=b.get(k))
    # New M11 local certificates are for parity probes only. Never splice
    # these or any new observations into M10's historical run.
    usable = not changed and set(diff) <= {'ca.pem','leaf.pem'}
    templates = {f'{k}/{f}':sha(text.encode()) for k,v in current['templates'].items()
                 for f,text in v.items()}
    return dict(source='bench/results/m10/standard.json',sha256=digest(path),
                usable_as_historical_baseline=usable, changed=changed, changed_inputs=diff,
                template_sha256=templates, cfg=prior['cfg'], executable=current['executable'],
                inputs=b, machine=prior['machine'], production=current['production_sha256'],
                layout=layout, groups=len(prior['groups']), direct_over_peak=prior['direct_over_peak_proxy'])


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    args=parser.parse_args()
    result=verify()
    with args.output.open('x') as handle:
        print(json.dumps(result,indent=2,allow_nan=False),file=handle)
    for key in ('usable_as_historical_baseline','changed','changed_inputs','groups','direct_over_peak'):
        print(key,result[key])
