"""Offline .text PC hits and task counts. Symbol substrings overlap, never add their shares."""
import argparse
from collections import Counter
import json
import re

from m8_report import audit, require
from m9_pairs import controls, read_controls
from run import HERE

SYMBOLS = ('http::header::', 'hash_elem_using::<http::header::name::HdrName>',
           '<&str as http::header::map::as_header_name::Sealed>::find', 'http::header::name::parse_hdr',
           '::uri::', '::legacy::pool::', 'Pool>::select', 'proxy::Lease as', '::sync::notify',
           '::scheduler::', '::task::', '::wake', '::time::wheel::Wheel>', '::sleep::Sleep',
           '::data::Stream', 'copy', 'memmove', 'memcpy')


def hits(rows):
    pc = Counter()
    for row in rows:
        p = row['profile']
        require(sum(p['symbols'].values()) == p['text_samples'] > 0, 'profile count')
        for symbol, n in p['symbols'].items():
            pc[re.sub(r'::h[0-9a-f]{16}|\[[0-9a-f]+\]', '', symbol)] += n
    return dict(samples=pc.total(), matching={part:sum(n for k,n in pc.items() if part in k)
                                             for part in SYMBOLS})


def diagnostics(rows):
    counts = Counter()
    for row in rows:
        d = row['diagnostics']
        counts.update({k:v for k,v in d.items() if k != 'workers'})
        for worker in d['workers']:
            counts.update(worker)
        counts.update({k:v for k,v in row['profile'].items() if k not in ('symbols','text_samples')})
        counts.update({'origin_sockets':row['origin_lifetime']['connections']})
    return dict(**hits(rows), lifetime=counts,
                per_request={k:v/counts['client_requests'] for k,v in counts.items()})


def control_cost(path):
    run = read_controls(path)
    controls(run)
    return {f'c{c}':diagnostics([r for r in run['rows'] if r['job']['kind']=='profile'
                                   and r['job']['concurrency']==c]) for c in (1,32)}


def report(folder, timer=False):
    result = control_cost(folder/'controls.json')
    trial = json.loads((folder/('timer-trial.json' if timer else 'trial.json')).read_text())
    audit(trial)
    elapsed = trial['elapsed_s']
    for label, build in [('a','baseline'), ('timer' if timer else 'b','kubio')]:
        sample = json.loads((folder/f'profile-{label}.json').read_text())
        audit(sample)
        cfg, meta = sample['cfg'], sample['meta']
        require(cfg['phase']=='sample' and cfg['duration']==3 and cfg['cases']==['a1']
                and cfg['repeat']==2 and cfg['backend_cpus']==[2] and cfg['backend']=='rust'
                and meta['executable']['kubio']==trial['meta']['executable'][build]
                and meta['cpu_sets']==trial['meta']['cpu_sets']
                and meta['templates']['kubio']==trial['meta']['templates']['kubio'], 'sample inputs')
        rows = sample['rows']
        calls = sum(row['upstream']['calls'] + 1 + sum(t['origin_calls'] for t in row['parity']) + len(row['tls'])
                    for row in rows)
        result[label] = dict(**hits(rows), origin_calls_with_probes=calls,
                             alloc_calls_per_request=sum(row['profile']['alloc_calls'] for row in rows)/calls,
                             requested_bytes_per_request=sum(row['profile']['requested_bytes'] for row in rows)/calls)
        elapsed += sample['elapsed_s']
    require(elapsed <= 180, 'combined profile/trial budget')
    return dict(**result, trial_with_profiles_s=elapsed)


if __name__ == '__main__':
    from pathlib import Path
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', nargs='?', type=Path, default=HERE/'results/m9')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--timer', action='store_true')
    mode.add_argument('--controls-only', type=Path, metavar='JSON')
    args = parser.parse_args()
    data = control_cost(args.controls_only) if args.controls_only else report(args.folder, args.timer)
    print(json.dumps(data, indent=2, allow_nan=False))
