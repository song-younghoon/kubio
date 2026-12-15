"""Fixed before traffic. Only compare paired rows within one condition."""
from statistics import median

from m8_report import require
from m11_plan import delta

BLOCKS = ('ASCR', 'SRAC', 'RCSA', 'CARS')
CONTRASTS = ('RS', 'SA', 'RA', 'CA', 'RC')


def plan(phase, branch=None):
    def job(v, case='closed', group='block', block=1, reverse=False):
        return dict(variant=v, case=case, group=group, block=block, reverse=reverse)

    if phase == 'smoke':
        return [job(v, c, 'diag') for v, c in zip('ASRC', ('closed', 'tls', 'h2', 'rate'))]
    if phase == 'primary':
        direct = job('direct', group='headroom')
        return ([direct] + [job(v, group='control') for v in 'AASS']
                + [job(v, block=i, reverse=i%2 == 0)
                   for i, order in enumerate(BLOCKS, 1) for v in order]
                + [job(v, group='diag') for v in 'ASRC'] + [dict(direct, block=2)])
    require(phase == 'follow' and branch in ('R','S','C','noise'), 'unknown follow-up')
    pair = {'C':'RC', 'noise':'AC'}.get(branch, 'A'+branch)
    cases = ('rate','tls','h2') if branch in ('R','S') else ('rate','closed')
    # Port reversal is balanced against order over four repeats.
    runs = [job(v, c, 'pair', i, i in (2,4)) for c in cases
            for i, order in enumerate((pair, pair[::-1], pair[::-1], pair)
                                      if c in ('rate','closed') else (pair, pair[::-1]), 1)
            for v in order]
    if branch == 'noise':
        return [job('direct', group='headroom')] + runs + [job('direct', group='headroom', block=2)]
    return runs + [job(v,c,'diag') for c in cases for v in pair]


def config(phase, branch=None):
    require((phase=='follow') == bool(branch), 'branch only for follow')
    n = len(plan(phase,branch))
    duration = {'smoke':1, 'primary':4, 'follow':5}[phase]
    reserve = 15 if phase=='smoke' else 20
    return dict(phase=phase, branch=branch, windows=n, warmup=1, duration=duration,
                overhead_s=n, reserve_s=reserve, estimate_s=n*(duration+2)+reserve,
                budget_s=30 if phase=='smoke' else 180)


def effects(rows):
    groups = {}
    for row in rows:
        j = row['job']
        if j['group']=='block':
            groups.setdefault(j['block'], {})[j['variant']] = row
    require(list(groups)==list(range(1,5)) and all(''.join(b)==order for b,order in
            zip(groups.values(),BLOCKS,strict=True)), 'incomplete block')
    return {k:[change(b[k[1]], b[k[0]]) for b in groups.values()] for k in CONTRASTS}


def change(base, candidate):
    diff = delta(base,candidate)
    # Multiplicative effects. (1+util)*(1+efficiency) == 1+rps, in fractions.
    diff['cores'] = 100*(candidate['cores']/base['cores']-1)
    diff['efficiency'] = 100*(base['cpu_us_per_ok']/candidate['cpu_us_per_ok']-1)
    return diff


def decision(rows):
    changes = effects(rows)
    controls = {v:change(*(r for r in rows if r['job']['group']=='control'
                          and r['job']['variant']==v)) for v in 'AS'}

    def gain(k):
        return median(x['rps'] for x in changes[k])

    def wins(k):
        return sum(x['rps']>0 and x['cpu']<0 for x in changes[k])

    gates = {k:gain(k)>=5 and gain(k)>abs(controls[k[1]]['rps']) and wins(k)>=3
             for k in ('RA','SA','CA','RS')}
    # Prefer the simpler S when its A contrast passes and R lacks extra evidence.
    branch = ('R' if gates['RA'] and gates['RS'] else 'S' if gates['SA']
              else 'C' if gates['CA'] and not gates['RA'] else 'noise')
    return dict(controls=controls, joint_wins={k:wins(k) for k in changes}, gates=gates, branch=branch)
