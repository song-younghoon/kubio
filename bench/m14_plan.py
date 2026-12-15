"""M14 schedules and performance gates for audited, uninstrumented A/G samples.

The controller separately verifies L1, the diagnostic observations, resource
equivalence, identities, histograms and any saturation concerns.
"""
from fractions import Fraction
from math import isfinite
from statistics import median


RULES = {
    'cause': 'Only run scores after the controlled sharing check and clean A/G '
             'single-port trials with the 128 limit and all permits returned. '
             'No L failures leaves natural reproduction unconfirmed.',
    'valid': 'Require all 24 ordered score windows including warmups, zero errors, '
             'timeouts, 503s and misses. Never score instrumented or overload trials.',
    'reference': 'Per block, concurrency and metric, A = (A1 + A2) / 2. '
                 'AA = 100 * abs(A2 - A1) / A. Change = 100 * (G / A - 1).',
    'closed': 'At 32 require median RPS change > max(5, median AA RPS), median CPU '
              'saving > max(3, median AA CPU), both improved in >=3 blocks and no '
              'median RPS or CPU direction reversal under A1 or A2.',
    'wide': 'At 128 hold if median RPS loss or CPU increase exceeds max(5, '
            'the respective 128 AA median).',
    'latency': 'Hold if G p99 exceeds twice the block A p99 in >=2 blocks '
               'at the same concurrency.',
}

WIDTH = {'closed': 32, 'wide': 128}
METRICS = ('rps', 'cpu', 'p50', 'p99', 'pss_kib', 'fds', 'reuse')
HIGHER_BETTER = ('rps', 'reuse')


def plan(phase):
    def job(block, case, variant):
        return dict(variant=variant, case=case, block=block, group=phase, reverse=False)

    if phase == 'cause':
        return [job(i, 'wide', v) for i, order in enumerate(('ALG', 'LGA', 'GAL'), 1)
                for v in order]
    if phase == 'score':
        return [job(i, case, v) for i, order in enumerate(('AAG', 'GAA', 'GAA', 'AAG'), 1)
                for case in (('closed', 'wide') if i % 2 else ('wide', 'closed'))
                for v in order]
    raise ValueError('unknown M14 phase')


def _values(row):
    m = row['metrics']
    for window in (row['warmup'], m):
        for key in ('ok', 'started', 'planned', 'errors', 'missed', 'timeouts', 'http_503'):
            if type(window[key]) is not int or window[key] < 0:
                raise ValueError('invalid count ' + key)
        if (not window['ok'] or window['started'] != window['ok'] or
                window['client_connections'] != WIDTH[row['job']['case']] or
                any(window[k] for k in ('planned', 'errors', 'missed', 'timeouts', 'http_503'))):
            raise ValueError('failed or mismatched score window')
    peak = row['resources']['peak']['servers']
    calls, new = row['upstream']['calls'], row['upstream']['connections']
    if (type(calls) is not int or type(new) is not int or
            calls != m['ok'] or not 0 <= new <= calls):
        raise ValueError('unmatched origin calls')
    values = dict(rps=m['rps'], cpu=row['cpu_us_per_ok'], p50=m['p50_ms'], p99=m['p99_ms'],
                  pss_kib=peak['pss_kib'], fds=peak['fds'])
    if (not all(type(x) in (int, float) and isfinite(x) and x > 0 for x in values.values())
            or values['p50'] > values['p99'] or row.get('error')):
        raise ValueError('invalid score')
    # Avoid passing a strict threshold due to binary floating-point rounding.
    result = {k: Fraction(str(x)) for k, x in values.items()}
    result['reuse'] = Fraction(100 * (calls - new), calls)
    return result


def _ratio(delta, base):
    # A trial with no upstream reuse has an undefined relative reuse change.
    return 100 * delta / base if base else None


def _median(values):
    return None if None in values else median(values)


def _compare(blocks, reference):
    return [{k: _ratio(b['G'][k] - b[reference][k], b[reference][k]) for k in METRICS}
            for b in blocks]


def _medians(changes):
    return {k: _median([c[k] for c in changes]) for k in METRICS}


def _case(rows, case):
    values = [(row['job']['variant'], _values(row)) for row in rows if row['job']['case'] == case]
    blocks = []
    for offset in range(0, len(values), 3):
        # A1 and A2 identify the earlier and later fresh A launches.
        pair = iter(('A1', 'A2'))
        b = {next(pair) if v == 'A' else 'G': value
             for v, value in values[offset:offset + 3]}
        b['A'] = {k: (b['A1'][k] + b['A2'][k]) / 2 for k in METRICS}
        blocks.append(b)
    aa = {}
    for k in METRICS:
        gaps = [_ratio(abs(b['A2'][k] - b['A1'][k]), b['A'][k]) for b in blocks]
        aa[k] = dict(values=gaps, median=_median(gaps), max=None if None in gaps else max(gaps))
    thresholds = dict(rps=max(5, aa['rps']['median']),
                      cpu=max(3 if case == 'closed' else 5, aa['cpu']['median']))
    changes = _compare(blocks, 'A')
    center = _medians(changes)
    sensitivity = {a: _medians(_compare(blocks, a)) for a in ('A1', 'A2')}
    signs = {k: [center[k], sensitivity['A1'][k], sensitivity['A2'][k]] for k in ('rps', 'cpu')}
    sensitivity['reversal'] = [k for k, values in signs.items() if min(values) < 0 < max(values)]
    improved = {k: sum((b['G'][k] > b['A'][k] if k in HIGHER_BETTER else b['G'][k] < b['A'][k])
                       for b in blocks) for k in METRICS}
    joint = sum(c['rps'] > 0 and c['cpu'] < 0 for c in changes)
    spikes = [dict(block=i, candidate_ms=b['G']['p99'], baseline_ms=b['A']['p99'])
              for i, b in enumerate(blocks, 1) if b['G']['p99'] > 2 * b['A']['p99']]
    return dict(blocks=blocks, aa=aa, thresholds=thresholds, changes=changes, median=center,
                sensitivity=sensitivity, improved=improved, joint=joint, spikes=spikes)


def _json(value):
    if isinstance(value, Fraction):
        return float(value)
    if isinstance(value, list):
        return [_json(x) for x in value]
    if isinstance(value, dict):
        return {k: _json(v) for k, v in value.items()}
    return value


def evaluate(rows):
    """Return only a performance result. Never promote a failed or partial trial."""
    try:
        if [r['job'] for r in rows] != plan('score'):
            raise ValueError('missing, duplicate or reordered score windows')
        previous = 0
        for row in rows:
            clock = row['window_ns']
            if not previous < clock['sent'] < clock['received']:
                raise ValueError('duplicate or overlapping windows')
            previous = clock['received']
        cases = {case: _case(rows, case) for case in WIDTH}
        c, w = cases['closed'], cases['wide']
        failures = {
            'closed_rps': c['median']['rps'] <= c['thresholds']['rps'],
            'closed_cpu': -c['median']['cpu'] <= c['thresholds']['cpu'],
            'closed_joint': c['joint'] < 3,
            'closed_reversal': bool(c['sensitivity']['reversal']),
            'wide_rps': -w['median']['rps'] > w['thresholds']['rps'],
            'wide_cpu': w['median']['cpu'] > w['thresholds']['cpu'],
            'closed_p99': len(c['spikes']) >= 2,
            'wide_p99': len(w['spikes']) >= 2,
        }
        reasons = [k for k, failed in failures.items() if failed]
        return dict(valid=True, passed=not reasons, reasons=reasons, cases=_json(cases))
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        return dict(valid=False, passed=False, reasons=['invalid_scores'], error=str(exc))
