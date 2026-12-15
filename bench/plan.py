"""M8 cycle limits and the canonical execution order, also used for auditing."""
import argparse
from pathlib import Path
from scope import CASES, PRODUCTS, support

# total wall seconds, warmup, measurement, repetitions
PROFILES = dict(smoke=(30, 0, 0, 1), quick=(180, 1, 5, 2),
                standard=(600, 2, 8, 3), extended=(14400, 15, 60, 5))
RESERVE = 4


def matrix(cfg):
    phase, names = cfg['phase'], cfg['servers']
    for rep in range(cfg['repeat']):
        pools = [(cfg['backend'], n) for n in cfg['backend_cpus']]
        if phase == 'origins':
            pools = [(lang, n) for n in (1, 2) for lang in ('go', 'rust')]
        for lang, count in pools[::(-1)**rep]:
            def job(name, case):
                return dict(product=name, case=case, backend=lang, backend_cpus=count,
                            repeat=rep, rate=cfg['rate'] if case == 'rate' else 0)
            if phase in ('origins', 'compare'):
                yield job('direct', 'a1')
            if phase != 'origins':
                i = rep % len(names)
                order = names[i:] + names[:i]
                for case in cfg['cases']:
                    for name in order:
                        yield job(name, case)


def check(cfg):
    budget, warm, duration, repeat = PROFILES[cfg['profile']]
    if not (RESERVE < cfg['time_budget'] <= budget and 1 <= cfg['rate'] <= 1000000):
        raise ValueError('invalid rate or time budget')
    for field in ('servers', 'cases', 'backend_cpus'):
        vals = cfg[field]
        if not vals or len(vals) != len(set(vals)):
            raise ValueError(f'invalid {field}')
    if cfg['phase'] == 'trial':
        if cfg['servers'] != ['baseline', 'kubio']:
            raise ValueError('expected previous and current Kubio')
    else:
        for name in cfg['servers']:
            for case in cfg['cases']:
                if support(name, case) != '실행 가능':
                    raise ValueError('deferred case')
    if not set(cfg['cases']) <= set(CASES):
        raise ValueError('invalid cases')
    extended = cfg['profile'] == 'extended'
    if extended:
        if cfg['duration'] < duration or cfg['warmup'] < warm or cfg['repeat'] < repeat:
            raise ValueError('extended requires at least 15+60 seconds and 5 repetitions')
    else:
        lo, hi = {'smoke': (0, 0), 'quick': (3, 5), 'standard': (8, 10)}[cfg['profile']]
        if not (lo <= cfg['duration'] <= hi and warm == cfg['warmup'] and 1 <= cfg['repeat'] <= repeat):
            raise ValueError('timing outside profile')
    if not 1 <= cfg['repeat'] <= 16 or not set(cfg['backend_cpus']) <= {1, 2}:
        raise ValueError('invalid repeat or CPU count')


def parse(argv=None):
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument('--profile', choices=PROFILES, default='quick')
    p.add_argument('--phase', choices=('origins','compare','trial','sample'), default='compare')
    p.add_argument('--servers', nargs='+', choices=PRODUCTS)
    p.add_argument('--cases', nargs='+', choices=CASES)
    p.add_argument('--backend', choices=('rust','go'), default='rust')
    p.add_argument('--backend-cpus', type=int, nargs='+', default=[2])
    p.add_argument('--rate', type=int, default=12000)
    for key in ('duration','warmup','repeat','time-budget'):
        p.add_argument('--'+key, type=int)
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--resume', action='store_true')
    p.add_argument('--output', type=Path)
    args = vars(p.parse_args(argv))
    out, dry, resume = (args.pop(k) for k in ('output','dry_run','resume'))
    if not dry and (not out or out.exists() != resume):
        p.error('choose a new --output path or --resume an existing one')
    profile = args['profile']
    for key, default in zip(('time_budget','warmup','duration','repeat'), PROFILES[profile]):
        if args[key] is None:
            args[key] = default
    if args['phase'] != 'compare' and args['servers']:
        p.error('--servers only selects products in compare')
    args['servers'] = args['servers'] or dict(compare=list(PRODUCTS), trial=['baseline','kubio'],
                                             origins=['go','rust'], sample=['kubio'])[args['phase']]
    if args['phase'] == 'origins':
        args.update(servers=list(PRODUCTS), backend_cpus=[1,2])
    args['cases'] = args['cases'] or (['a1','rate','h2'] if profile in ('standard','extended')
                                     and args['phase'] == 'compare' else ['a1'])
    if (args['phase'] == 'origins' or profile == 'smoke') and args['cases'] != ['a1']:
        p.error('origins and smoke use one built-in scenario')
    try:
        check(args)
    except ValueError as e:
        p.error(str(e))
    count = len(list(matrix(args)))
    work = count * (args['warmup'] + args['duration'])
    estimate = work + count * (1.5 if profile == 'smoke' else 1) + RESERVE + 2
    print(f"{profile} {count} samples including direct controls, {work}s load, "
          f"~{estimate}s with startup/checks/cleanup, budget {args['time_budget']}s", flush=True)
    if estimate > args['time_budget']:
        p.error('over budget, defer lower-priority cases')
    return args, out, dry, resume
