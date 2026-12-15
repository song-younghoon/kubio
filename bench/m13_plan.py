"""M13 order and decision rules, independent of the live server and recorder.

Call selection/follow on the audited score rows only. The controller separately
validates process identities, configuration, resource budgets and L1 evidence.
"""
from fractions import Fraction
from math import isfinite
from statistics import median


BLOCKS = (
    ('A', 'A', 'R2', 'C1', 'R1'),
    ('R2', 'R1', 'A', 'A', 'C1'),
    ('R1', 'C1', 'R2', 'A', 'A'),
    ('C1', 'A', 'A', 'R1', 'R2'),
)
METRICS = ('rps', 'cpu', 'p99')
RULES = {
    'validation': 'Require audited rows in exact order, all blocks or pairs, no failed startup or bad response.',
    'baseline': 'Per metric and block, A = (A1 + A2) / 2. AA = 100 * abs(A2 - A1) / A.',
    'change': '100 * (X / reference - 1), paired by block. Report medians of changes.',
    'candidate': 'Median RPS gain > max(5, median AA RPS), median CPU saving > max(3, median AA CPU), '
                 'both improved in >=3 blocks, no direction reversal using A1 or A2, p99 > 2*A in <2 blocks.',
    'preference': 'If both pass, choose R1 unless C1/R1 gains >5% RPS and saves >3% CPU in paired '
                  'medians with >=3 joint wins.',
    'distribution': 'If neither passes, only diagnose when R2/A has >=3 joint wins and R1 trails R2 '
                    'in RPS in >=3 blocks. No reselection.',
    'quality': 'Each rate window including A needs p99 <=10 ms and (errors + missed) / planned <=0.001.',
    'hold': 'No recommendation for failed quality or equivalence, incomplete evidence, rate CPU up '
            'in >=3 pairs with median >5%, rate p99 >2*A in >=3 pairs, or both RPS losses >10% '
            'in either 1x32 or 4x8 h2. Never pool those layouts.',
}


def plan(phase, branch=None):
    def job(v, case, block, group):
        return dict(variant=v, block=block, case=case, group=group, reverse=block % 2 == 0)

    if phase == 'primary' and branch is None:
        return [job(v, 'closed', i, 'block') for i, order in enumerate(BLOCKS, 1) for v in order]
    if phase != 'follow' or branch not in ('R1', 'C1', 'distribution'):
        raise ValueError('unknown M13 phase or branch')
    diagnostic = branch == 'distribution'
    cases = ('closed', 'wide') if diagnostic else ('rate', 'h2x1', 'h2x4')
    ax = ('A', 'R1' if diagnostic else branch)
    xa = ax[::-1]
    return [job(v, case, i, 'pair') for case in cases
            for i, order in enumerate((ax, xa, xa, ax) if case == 'rate' else (ax, xa), 1)
            for v in order]


def _values(row):
    m = row['metrics']
    values = dict(rps=m['rps'], cpu=row['cpu_us_per_ok'], p99=m['p99_ms'])
    if not all(type(x) in (int, float) and isfinite(x) and x > 0 for x in values.values()):
        raise ValueError('invalid score')
    # Exact decimal ratios prevent 105 / 100 - 1 from passing a strict 5% gate.
    return {k: Fraction(str(x)) for k, x in values.items()}


def _json(value):
    if isinstance(value, Fraction):
        return float(value)
    if isinstance(value, list):
        return [_json(x) for x in value]
    if isinstance(value, dict):
        return {k: _json(v) for k, v in value.items()}
    return value


def _validated(rows, jobs):
    if [row['job'] for row in rows] != jobs:
        raise ValueError('missing, duplicate or reordered windows')
    # A1 and A2 intentionally have the same job, but must be separate launches.
    if len({id(row) for row in rows}) != len(rows):
        raise ValueError('repeated row')
    if all('window_ns' in row for row in rows):
        if any(a['window_ns']['received'] >= b['window_ns']['sent']
               for a, b in zip(rows, rows[1:])):
            raise ValueError('duplicate or overlapping windows')
    values = []
    for row in rows:
        m = row['metrics']
        counts = [m[k] for k in ('ok', 'errors', 'missed', 'timeouts', 'planned')]
        if not all(type(n) is int and n >= 0 for n in counts):
            raise ValueError('invalid counts')
        ok, failed, missed, timeouts, planned = counts
        if not ok or timeouts > failed or row.get('error'):
            raise ValueError('invalid window')
        if row['job']['case'] == 'rate':
            passed = m['p99_ms'] <= 10 and (failed + missed) * 1000 <= planned
            if planned != 60000 or ok + failed + missed != planned or row['slo'] is not passed:
                raise ValueError('invalid rate accounting')
        elif failed or missed or planned:
            raise ValueError('failed closed-loop window')
        values.append(_values(row))
    return values


def _contrast(pairs):
    # Always candidate/reference, irrespective of execution order.
    changes = [{k: 100 * (x[k] / base[k] - 1) for k in METRICS} for x, base in pairs]
    spikes = [dict(block=i, candidate_ms=x['p99'], baseline_ms=base['p99'])
              for i, (x, base) in enumerate(pairs, 1) if x['p99'] > 2 * base['p99']]
    return dict(changes=changes,
                median={k: median(d[k] for d in changes) for k in METRICS},
                improved={k: sum(d[k] > 0 if k == 'rps' else d[k] < 0 for d in changes) for k in METRICS},
                joint=sum(d['rps'] > 0 and d['cpu'] < 0 for d in changes), spikes=spikes)


def _gain(comparison, rps, cpu):
    return (comparison['median']['rps'] > rps and comparison['median']['cpu'] < -cpu
            and comparison['joint'] >= 3)


def selection(rows):
    """Return the only authorized follow-up, or no branch on incomplete evidence."""
    try:
        values = _validated(rows, plan('primary'))
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        return dict(valid=False, branch=None, error=str(exc))
    blocks = []
    for i, order in enumerate(BLOCKS):
        labels = iter(('A1', 'A2'))
        block = {next(labels) if v == 'A' else v: values[5*i + j] for j, v in enumerate(order)}
        block['A'] = {k: (block['A1'][k] + block['A2'][k]) / 2 for k in METRICS}
        blocks.append(block)
    aa = {}
    for k in METRICS:
        gaps = [100 * abs(b['A2'][k] - b['A1'][k]) / b['A'][k] for b in blocks]
        aa[k] = dict(values=gaps, median=median(gaps), max=max(gaps))
    thresholds = dict(rps=max(5, aa['rps']['median']), cpu=max(3, aa['cpu']['median']))

    def compare(v, reference):
        return _contrast([(b[v], b[reference]) for b in blocks])

    contrasts = {v+'/'+ref: compare(v, ref) for v, ref in
                 (('R2', 'A'), ('R1', 'A'), ('C1', 'A'), ('R1', 'R2'), ('C1', 'R1'))}
    sensitivity, gates = {}, {}
    for v in ('R2', 'R1', 'C1'):
        main = contrasts[v+'/A']
        check = {a: compare(v, a)['median'] for a in ('A1', 'A2')}
        # Check against both single-A choices and the predeclared mean.
        signs = {k: [main['median'][k], check['A1'][k], check['A2'][k]] for k in ('rps', 'cpu')}
        check['reversal'] = [k for k, deltas in signs.items() if min(deltas) < 0 < max(deltas)]
        sensitivity[v] = check
        if v != 'R2':
            gates[v] = (_gain(main, **thresholds) and not check['reversal'] and len(main['spikes']) < 2)
    c_advantage = _gain(contrasts['C1/R1'], 5, 3)
    slower = sum(d['rps'] < 0 for d in contrasts['R1/R2']['changes'])
    branch = None
    if gates['C1'] and (not gates['R1'] or c_advantage):
        branch = 'C1'
    elif gates['R1']:
        branch = 'R1'
    elif contrasts['R2/A']['joint'] >= 3 and slower >= 3:
        branch = 'distribution'
    return _json(dict(valid=True, branch=branch, blocks=blocks, aa=aa, thresholds=thresholds,
                      contrasts=contrasts, sensitivity=sensitivity, gates=gates,
                      c_advantage=c_advantage, r1_slower_blocks=slower))


def follow(rows, branch):
    """Apply paired gates after the caller has checked integrity and resource equivalence."""
    try:
        values = _validated(rows, plan('follow', branch))
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        return dict(valid=False, recommendation=None, error=str(exc))
    pairs, failures, reasons = {}, [], []
    for i in range(0, len(rows), 2):
        job = rows[i]['job']
        left, right = values[i:i+2]
        pair = (right, left) if job['variant'] == 'A' else (left, right)
        pairs.setdefault(job['case'], []).append(pair)
    contrasts = {case: _contrast(group) for case, group in pairs.items()}
    if branch == 'distribution':
        reasons.append('diagnostic_only')
    else:
        failures = [row['job'] for row in rows if row['job']['case'] == 'rate' and not row['slo']]
        if failures:
            reasons.append('rate_quality')
        rate = contrasts['rate']
        if sum(d['cpu'] > 0 for d in rate['changes']) >= 3 and rate['median']['cpu'] > 5:
            reasons.append('rate_cpu')
        if len(rate['spikes']) >= 3:
            reasons.append('rate_p99')
        for case in ('h2x1', 'h2x4'):
            if all(d['rps'] < -10 for d in contrasts[case]['changes']):
                reasons.append(case+'_throughput')
    return _json(dict(valid=True, recommendation=None if reasons else branch, contrasts=contrasts,
                      quality_failures=failures, reasons=reasons))
