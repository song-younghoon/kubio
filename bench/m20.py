"""M20 short profiles. Dry-run seals a plan before any traffic can be sent."""
import argparse
import hashlib
import itertools
import json
import os
from pathlib import Path
import random
import signal
import tempfile
import time

import products
from experiment import checkpoint, environment, exclusive, restore, stamp
from m8 import expire, work
from m8_report import require
from m11_cpu import topology
from m20_sample import NAMES, configure, normalized, sample

HERE = Path(__file__).resolve().parent
BUNDLE = HERE.parent/'dist/m19'
M19 = HERE/'results/m19'
SEED = 20261215
PROFILES = dict(smoke=('L1', 30, .5, 1), quick=('L2', 180, 1, 2), standard=('L3', 600, 2, 8))
RESERVE = 4


def schedule(phase, arms, omit=()):
    """Balance mean positions exactly with three permutations, shuffle labels per condition."""
    rows = []

    def add(case, block, order):
        chosen = [v for v in order if v+case not in omit and case not in omit]
        rows.extend(dict(case=case, block=block, arm=a, pos=i) for i, a in enumerate(chosen, 1))

    if phase == 'L1':
        for arm, case in zip('KCNTPK', 'HFSDMT'):
            if arm in arms:
                add(case, 1, [arm])
    elif phase == 'L2':
        for b in (1, 2):
            for case in 'HWD':
                add(case, b, ['direct'])
        for i, case in enumerate('WMDT'):
            j = i % len(arms)
            order = arms[j:]+arms[:j]
            add(case, 1, order)
            add(case, 2, order[::-1])
    else:
        rng = random.Random(SEED)
        orders = {}
        for case in 'HFS':
            a = [x for x in arms if x+case not in omit]
            rng.shuffle(a)
            n = len(a)
            # For five arms each position sum is six (zero-based).
            choices = []
            for b in itertools.permutations(a):
                c = sorted(a, key=lambda x: -(a.index(x)+b.index(x)))
                positions = [[p.index(x) for p in (a,b,c)] for x in a]
                if all(len(set(v)) >= min(2,n) and abs(2*sum(v)-3*(n-1)) <= 1 for v in positions):
                    choices.append((a,b,c))
            orders[case] = rng.choice(choices) if choices else (a, a[::-1], a[1:]+a[:1])
        for b, cases in enumerate(('HFS', 'FSH', 'SHF')):
            for case in cases:
                add(case, b+1, orders[case][b])
    return rows


def plan(profile, arms, overhead):
    phase, budget, warm, duration = PROFILES[profile]
    priority = {'L1': [], 'L2': ['T', 'D', 'M', 'W'], 'L3': ['PF', 'PS', 'S', 'F', 'PH']}[phase]
    omit = []
    while True:
        jobs = schedule(phase, arms, omit)
        estimate = 2 + RESERVE + (warm + duration + overhead)*len(jobs)
        if estimate <= budget:
            break
        require(len(omit) < len(priority), 'insufficient stage budget')
        omit.append(priority[len(omit)])
    return dict(phase=phase, profile=profile, arms=arms, seed=SEED, jobs=jobs, duration=duration, warmup=warm,
                budget=budget, setup_s=2, per_job_s=overhead, reserve_s=RESERVE, estimate_s=round(estimate, 3),
                omit=omit, shed_order=priority, on_failure='retain invalid row, no automatic retry or imputation',
                timeouts='alarm budget minus reserve; startup 3s, driver request 3s, stop 2s, TERM/QUIT 0.8s then KILL')


def preflight():
    layout = topology()
    root = work()
    certs = root/'m8-certs'
    bins = dict(driver=root/'m20load', rust=root/'origin20-target/release/rust-origin')
    releases = json.loads((M19/'m20.json').read_text())
    require(releases == json.loads((BUNDLE/'manifest.json').read_text()), 'M19 manifest mismatch')
    available, absent, templates = {}, {}, {}
    for a, name in NAMES.items():
        kind = 'general' if a == 'K' else 'pgo'
        exe = BUNDLE/kind/'kubio' if name == 'kubio' else products.binary(name)
        if not exe.is_file():
            absent[a] = str(exe)
            continue
        if name == 'kubio':
            pin = releases['files'][kind]
            require(products.digest(exe) == pin['sha256'] and exe.stat().st_size == pin['bytes'], 'wrong '+kind)
        v = products.version(name, exe)
        if name == 'kubio':
            record = json.loads((M19/(pin['arm']+'.json')).read_text())
            require(v['output'] == pin['version'] and record['sha256'] == pin['sha256'], 'wrong M19 build')
            v.update(build=record['command'], features=pin['features'], rust=pin['rust'],
                     profile_sha256=record.get('profile_sha256'), source='M19 '+kind+' / '+pin['arm']+'.json')
        else:
            v.update(source=v['url'])
        available[a] = dict(v, path=str(exe), platform='linux/amd64')
        bins[a] = exe
        with tempfile.TemporaryDirectory(dir=root) as temp:
            folder = Path(temp)
            _, files = configure(a, folder, 18080, 18443, 19000, certs, exe)
            templates[a] = normalized(files, folder, 18080, 18443, 19000)
    require(available and templates.get('K', templates.get('P')) == templates.get('P', templates.get('K')),
            'K/P configuration drift')
    sources = [HERE/f for f in ('m20.py','m20_sample.py','m10_resources.py','m11_cpu.py','m8_server.py',
               'products.py','m8.py','m10.py','m11.py','m14.py','m17.py','experiment.py','m10load/main.go',
               'rust-origin/src/main.rs','rust-origin/Cargo.lock','rust-origin/Cargo.toml','build_m20tools.sh',
               'm12load.patch','m13load.patch','m13_dist.patch','m17load.patch','m19load.patch','m20load.patch',
               'm17origin.patch','m19origin.patch','m20origin.patch')]
    if 'C' in bins:
        env = environment(dict(bins, caddy=bins['C']), layout['allowed'], sources)
    else:
        import platform
        env = dict(platform=platform.platform(), cpu=platform.processor(), affinity=layout['allowed'],
                   inputs={p.name:products.digest(p) for p in sources},
                   executable={a:dict(bytes=p.stat().st_size, sha256=products.digest(p)) for a,p in bins.items()})
    return dict(layout=layout, env=env, products=available, absent=absent, releases=releases, templates=templates,
                certs={p:products.digest(certs/p) for p in ('ca.pem','leaf.pem')},
                paths={a:str(p) for a,p in bins.items()}, boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()), bins


def fingerprint(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, allow_nan=False).encode()).hexdigest()


def persist(out, data):
    with tempfile.NamedTemporaryFile(dir=out.parent, delete=False) as f:
        try:
            f.write(json.dumps(data, allow_nan=False, separators=(',', ':')).encode()+b'\n')
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, out)
        finally:
            Path(f.name).unlink(missing_ok=True)


def previous(out, phase, meta):
    if phase == 'L1':
        return None, 1.2
    path = out.with_name(('L1' if phase == 'L2' else 'L2')+'.json')
    prev = json.loads(path.read_text())
    require(prev['complete'] and prev['meta'] == meta, 'different or incomplete previous stage')
    if phase == 'L2':
        require(all('failure' not in r for r in prev['rows']), 'L1 failed')
        return products.digest(path), .7
    extra = max(r['elapsed_s']-3 for r in prev['rows'])
    return products.digest(path), max(.7, round(extra+.35, 3))


def check_prefix(data, jobs):
    require(not data.get('complete') and [r['job'] for r in data['rows']] == jobs[:len(data['rows'])],
            'complete or inconsistent checkpoint')
    for row in data['rows']:
        require(row['digest'] == fingerprint({k:v for k,v in row.items() if k != 'digest'}), 'row changed')


def run(profile, out, dry, resume):
    begin = time.monotonic()
    phase, budget, *_ = PROFILES[profile]
    lock = out.with_suffix('.plan.json')
    require(out.name == phase+'.json', 'use a fresh directory and L1.json, L2.json, L3.json')
    meta, bins = preflight()
    prior, overhead = previous(out, phase, meta)
    cfg = plan(profile, ''.join(meta['products']), overhead)
    expected = json.loads(json.dumps(dict(schema='m20', cfg=cfg, meta=meta, previous_sha256=prior)))
    if dry and not resume:
        require(not lock.exists() and not out.exists(), 'new directory required')
        checkpoint(lock, expected)
    require(expected == json.loads(lock.read_text()), 'run --dry-run first with identical inputs')
    data = restore(out, expected, resume)
    jobs = cfg['jobs']
    check_prefix(data, jobs)
    spent = data.get('elapsed_s', 0)
    require(0 <= spent < budget-RESERVE and not data.get('in_flight'), 'no budget, or unknown interrupted time')
    print(phase, len(jobs), 'jobs', cfg['estimate_s'], 's including reserve', budget-spent, 's available',
          'omit', cfg['omit'], 'missing', meta['absent'], flush=True)
    print(' '.join(f"{j['block']}{j['case']}/{j['arm']}" for j in jobs), flush=True)
    if dry:
        return

    def elapsed():
        return spent + time.monotonic() - begin

    remaining = budget-RESERVE-elapsed()
    require(remaining > 0, 'no time for cleanup')
    signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, remaining)
    row = None
    try:
        data.update(complete=False, in_flight=True)
        persist(out, data)
        for job in jobs[len(data['rows']):]:
            require(elapsed()+cfg['warmup']+cfg['duration'] < budget-RESERVE, 'budget exhausted')
            row = dict(job=job, started_utc=stamp(), start_s=elapsed(), loadavg=os.getloadavg())
            try:
                with tempfile.TemporaryDirectory(dir=work(), prefix='m20.') as temp:
                    sample(Path(temp), row, cfg, bins, meta)
            except Exception as e:
                row['failure'] = f'{type(e).__name__}: {e}'
            row['elapsed_s'] = elapsed()-row['start_s']
            row['digest'] = fingerprint(row)
            data['rows'].append(row)
            print(len(data['rows']), job, row.get('failure', round(row.get('metrics',{}).get('rps',0))),
                  f'{budget-elapsed():.2f}s left', flush=True)
            row = None
            data['elapsed_s'] = elapsed()
            persist(out, data)
        data['complete'] = True
    except BaseException as e:
        data.setdefault('interruptions', []).append(dict(partial=row, error=repr(e), at_s=elapsed()))
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        data.update(in_flight=False, elapsed_s=elapsed(), end_utc=stamp())
        persist(out, data)
    require(elapsed() <= budget, 'stage over budget')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', required=True, choices=PROFILES)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--resume', action='store_true')
    args = parser.parse_args()
    with exclusive():
        run(args.profile, args.output.resolve(), args.dry_run, args.resume)
