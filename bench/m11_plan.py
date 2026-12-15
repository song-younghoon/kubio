"""Predeclared M11 sequence. Pair IDs are local to a case and a single cycle."""
from statistics import median

from m8_report import require

PRIMARY = ('AA', 'AB', 'BA', 'BA', 'AB')
BLOCKS = ('ABDC', 'BCAD', 'CDBA', 'DACB')
CONTRASTS = ('AB','CD','AC','BD')


def job(variant, case, pair, order, diagnostic=False):
    return dict(variant=variant, case=case, pair=pair, order=order, workers=diagnostic,
                reverse=bool(pair and pair % 2 == 0), connections=0)


def masks(j, cpus):
    """Per process, per execution worker. The process mask always stays at P,Q."""
    v = j['variant']
    require(v in {'A','B','C','D'} and len(set(cpus)) == len(cpus) == 2, 'invalid placement')
    pair = sorted(cpus)
    order = pair[::-1] if j['reverse'] else pair
    workers = [[p] for p in order] if v in 'BD' else [pair, pair]
    return [[w] for w in workers] if v in 'CD' else [workers]


def config(phase):
    count = {'smoke':4, 'primary':24, 'structure':24}[phase]
    seconds = 1 if phase == 'smoke' else 4
    reserve = 12 if phase == 'smoke' else 18
    return dict(phase=phase, warmup=1, duration=seconds, windows=count, overhead_s=count,
                reserve_s=reserve, estimate_s=count*(2+seconds)+reserve,
                budget_s=30 if phase=='smoke' else 180)


def plan(phase, contrast=None, pairs=4):
    if phase == 'smoke':
        return [job(v,'rate' if v in 'BD' else 'closed',1,'ABCD',v in 'BC') for v in 'ABCD']
    if phase == 'primary':
        require(type(pairs) is int and 0 <= pairs <= 4, 'invalid pair count')
        scored = [job(v,c,i,order) for i,order in enumerate(PRIMARY[:pairs+1])
                  for c in ('closed','rate') for v in order]
        return scored + [job(v,c,1,'AB',True) for c in ('closed','rate') for v in 'AB']
    if phase == 'structure':
        jobs = [job(v,'closed',i,order) for i,order in enumerate(BLOCKS,1) for v in order]
        if contrast is not None:
            require(contrast in CONTRASTS, 'unknown contrast')
            jobs += [job(v,'rate',i,order) for i,order in enumerate((contrast,contrast[::-1]),1)
                     for v in order]
        return jobs + [job(v,'closed',1,'ABCD',True) for v in 'ABCD']
    raise ValueError('invalid phase')


def values(row):
    m = row['metrics']
    return dict(rps=m['rps'], cpu=row['cpu_us_per_ok'], p99=m['p99_ms'])


def delta(left, right):
    a,b = values(left),values(right)
    return {k:100*(b[k]/a[k]-1) for k in a}


def contrasts(rows):
    """Within each four-way block, never across blocks or against historical runs."""
    require([r['job'] for r in rows[:16]]==plan('structure')[:16], 'missing structure block')
    blocks = [{r['job']['variant']:r for r in rows[i:i+4]} for i in range(0,16,4)]
    return {k:[delta(b[k[0]],b[k[1]]) for b in blocks] for k in CONTRASTS}


def strongest(rows):
    # Choose once before rate traffic. Stable ordering breaks ties.
    changes = contrasts(rows)
    return max(CONTRASTS, key=lambda k:median(d['rps'] for d in changes[k]))
