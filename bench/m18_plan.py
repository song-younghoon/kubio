"""Fixed M18 schedules and offline numerical gates.

Separate checks cover process and binary identity, diagnostic counters, headroom,
resource return and protocol correctness. A numerical pass alone cannot ship X.
"""
from fractions import Fraction
from math import isclose, isfinite
from statistics import median

from m13_audit import client
from m15_plan import _check_window, _json
from m16_plan import _resource_review
from m17_plan import BODY_HASH, _compare, connections


PRIMARY = ('closed', 'wide')
FOLLOW = ('rate', 'closed', 'h2x1', 'h2x4')
RULES = {
    'cases': 'Closed=32, wide=128, rate=12000/s, h2x1=1x32, h2x4=4x8. '
             '1 KiB except follow closed=64 KiB.',
    'windows': 'Warmup 1s, measured 2s diag/follow or 3s primary/isolate. '
               'Require ordered disjoint windows, verified bytes, merged histograms, socket '
               'identity, origin counts and CPU denominator. No primary errors or misses.',
    'diag': 'Latin square at 32. Compare B/A, C/A, B/T, T/A, B/C within each block. '
            'Diagnostic comparisons cannot authorize adoption.',
    'reference': 'Per metric A=(A1+A2)/2. delta=100*(X/A-1), AA=100*abs(A2-A1)/A. '
                 'Use raw differences across a metric if a reference is zero.',
    'wide': 'Require CPU saving > max(5%, CPU AA median) and at least 3/4 decreases. '
            'Require >=3/4 normalized accept decreases. Mark 30% median saving separately. '
            'Hold for >=3/4 increases beyond block AA gap or insufficient evidence.',
    'closed': 'For each of CPU increase and RPS loss, hold if median >3% or >=3/4 '
              'blocks >5%. Hold if A1 vs A2 changes the >5% median or 3/4 decision.',
    'guards': 'Hold for wide median RPS loss >3%, >=2 p99 spikes above twice A at either '
              'width or unresolved resource or unused-connection growth.',
    'quality': '12000/s p99 <=10ms from scheduled arrival to verification and '
               '1000*(misses+errors) <=24000. Hold on A failure. Reject X errors or failure.',
    'follow': 'For each case hold if both pairs have CPU increase >5%, both throughput '
              'loss >5% or both p99 above twice A. Use ms/GiB and MiB/s for 64 KiB.',
    'isolate': 'On valid primary failure only. AXY/YXA at the most affected width. '
               'Y is a reduced diagnostic candidate and cannot be adopted.',
}


def body_bytes(phase, case):
    return 65536 if (phase, case) == ('follow', 'closed') else 1024


def duration(phase):
    return {'diag': 2, 'primary': 3, 'follow': 2, 'isolate': 3}[phase]


def plan(phase, case=None):
    def job(i, c, v):
        return dict(variant=v, case=c, block=i, group=phase, reverse=False)

    if phase == 'diag' and case is None:
        return [job(i, 'closed', v) for i, order in enumerate(('ACBT', 'CTAB', 'TBCA', 'BATC'), 1)
                for v in order]
    if phase == 'primary' and case is None:
        return [job(i, c, v) for i, order in enumerate(('AAX', 'XAA', 'XAA', 'AAX'), 1)
                for c in (PRIMARY if i % 2 else PRIMARY[::-1]) for v in order]
    if phase == 'follow' and case is None:
        return [job(i, c, v) for c in FOLLOW
                for i, order in enumerate(('AX', 'XA'), 1) for v in order]
    if phase == 'isolate' and case in PRIMARY:
        return [job(i, case, v) for i, order in enumerate(('AXY', 'YXA'), 1) for v in order]
    raise ValueError('invalid M18 phase or isolation case')


def _values(row):
    j, m = row['job'], row['metrics']
    phase, case = j['group'], j['case']
    size = body_bytes(phase, case)
    sockets = []
    for x, elapsed, origin in [(row['warmup'], 1, row['warmup_origin']),
                               (m, duration(phase), row['upstream'])]:
        _check_window(x, case, elapsed)
        sockets.append(client(x, case, elapsed, row['targets']))
        if (x['body_bytes'] != size or x['verified_bytes'] != size*x['ok']
                or x['sha256'] != BODY_HASH[size]):
            raise ValueError('incorrect body, length or verification count')
        if origin['calls'] != origin['h1'] or not x['ok'] <= origin['calls'] <= x['started']:
            raise ValueError('missing origin calls, retry or invalid accepts')
        counts = connections(x['ok'], origin['calls'], origin['connections'], origin['first'], x['seconds'])
        if (type(origin['unused']) is not int or type(origin['closed']) is not int
                or not 0 <= origin['unused'] <= origin['closed']):
            raise ValueError('bad unused closure count')
        counts.update(unused=Fraction(origin['unused']),
                      unused_per_10k=Fraction(10000*origin['unused'], x['ok']))
        if case.startswith('h2') and any(s['peak'] != s['concurrency'] for s in x['sockets']):
            raise ValueError('missing h2 concurrency')
    if sockets[0].keys() != sockets[1].keys() or m['reused'] != m['ok']:
        raise ValueError('client connection changed')
    quality = None
    if case == 'rate':
        quality = m['p99_ms'] <= 10 and (m['errors']+m['missed'])*1000 <= m['planned']
    if row['slo'] is not quality or row.get('error'):
        raise ValueError('failed run or inconsistent SLO')
    r = row['resources']
    peak = r['peak']['servers']
    cpu = sum(p['user_s'] + p['system_s'] for p in r['servers'])
    if not isclose(cpu*1e6/m['ok'], row['cpu_us_per_ok']):
        raise ValueError('CPU denominator mismatch')
    values = dict(rps=m['rps'], cpu=row['cpu_us_per_ok'], p50=m['p50_ms'], p99=m['p99_ms'],
                  worst_upper_ms=max(map(int, m['histogram']))/1e6,
                  pss_kib=peak['pss_kib'], fds=peak['fds'])
    if (not all(type(x) in (int, float) and isfinite(x) and x > 0 for x in values.values())
            or not values['p50'] <= values['p99'] <= values['worst_upper_ms']):
        raise ValueError('invalid score')
    # Compare strict thresholds before rounding. The verified fixed response
    # size makes ms/GiB and MiB/s exact scaled equivalents of us/ok and RPS.
    result = {k: Fraction(str(x)) for k, x in values.items()}
    result.update(cpu_ms_gib=result['cpu']*2**30/(1000*size),
                  mib_s=result['rps']*size/2**20)
    result.update(counts)
    return result


def _case(rows, phase, case):
    blocks = [{} for _ in range(4 if phase in ('diag', 'primary') else 2)]
    for row in rows:
        j = row['job']
        if j['case'] == case:
            block = blocks[j['block']-1]
            key = j['variant']
            if phase == 'primary' and key == 'A':
                key = 'A2' if 'A1' in block else 'A1'
            block[key] = _values(row)
    if phase in ('diag', 'isolate'):
        pairs = {}
        labels = ('B/A', 'C/A', 'B/T', 'T/A', 'B/C') if phase == 'diag' else ('X/A', 'Y/A', 'Y/X')
        for label in labels:
            pair = _compare(blocks, *label.split('/'))
            # M17 was limited to two paired blocks. Check all four in the Latin square.
            pair['reversals'] = [k for k in pair['median']
                                 if min(t[k] for t in pair['changes']) < 0 <
                                 max(t[k] for t in pair['changes'])]
            pairs[label] = pair
        return dict(blocks=blocks, pairs=pairs)
    if phase == 'primary':
        for b in blocks:
            b['A'] = {k: (b['A1'][k]+b['A2'][k])/2 for k in b['A1']}
    result = _compare(blocks, 'X')
    if phase == 'primary':
        # Unlike M17, greater control variation never relaxes the regression guards.
        del result['thresholds']
    return dict(blocks=blocks, **result)


def _connections(c, key):
    increases = [b['X'][key]-b['A'][key] for b in c['blocks']]
    gaps = [abs(b['A2'][key]-b['A1'][key]) for b in c['blocks']]
    flags = [i for i, (x, g) in enumerate(zip(increases, gaps, strict=True), 1) if x > g]
    saving = None if key in c['absolute_units'] else -c['median'][key]
    return dict(metric=key, changes=increases, gaps=gaps, blocks=flags, required=len(flags) >= 3,
                improved=c['improved'][key], saving_pct=saving)


def _sensitivity(c, key, sign):
    by_control = {}
    for ref in ('A1', 'A2'):
        losses = [sign*100*(b['X'][key]-b[ref][key])/b[ref][key] for b in c['blocks']]
        by_control[ref] = dict(losses=losses, median_gt_5=median(losses) > 5,
                               repeated_gt_5=sum(x > 5 for x in losses) >= 3)
    differs = any(by_control['A1'][k] != by_control['A2'][k]
                  for k in ('median_gt_5', 'repeated_gt_5'))
    return dict(controls=by_control, differs=differs)


def _primary(cases):
    wide, closed = cases['wide'], cases['closed']
    for c in cases.values():
        c['guards'] = []
        c['unused_review'] = _connections(c, 'unused_per_10k')
    saving = -wide['median']['cpu']
    threshold = max(5, wide['aa']['cpu']['median'])
    qualified = saving > threshold and wide['improved']['cpu'] >= 3
    wide['gain'] = dict(metric='cpu', saving=saving, threshold=threshold, qualified=qualified)
    if not qualified:
        wide['guards'].append('wide_cpu_minimum')
    review = _connections(wide, 'new_per_10k')
    review.update(goal_pct=30, goal_met=review['saving_pct'] is not None and review['saving_pct'] >= 30)
    if review['improved'] < 3:
        wide['guards'].append('wide_accept_consistency')
    if review['required']:
        wide['guards'].append('wide_accept_increase')

    closed['sensitivity_review'] = {}
    for metric, sign in (('rps', -1), ('cpu', 1)):
        check = _sensitivity(closed, metric, sign)
        closed['sensitivity_review'][metric] = check
        if check['differs']:
            closed['guards'].append('closed_'+metric+'_uncertain')
        if sum(sign*t[metric] > 5 for t in closed['changes']) >= 3:
            closed['guards'].append('closed_'+metric+'_repeated')
    if closed['median']['cpu'] > 3:
        closed['guards'].append('closed_cpu_increase')
    for name, c in cases.items():
        if c['median']['rps'] < -3:
            c['guards'].append(name+'_rps_loss')
        if len(c['spikes']) >= 2:
            c['guards'].append(name+'_p99')

    def severity(name):
        c = cases[name]
        return bool(c['guards']), max(-c['median']['rps']/3, c['median']['cpu']/3,
                                      sorted(t['p99'] for t in c['changes'])[-2]/100)

    reasons = [reason for c in cases.values() for reason in c['guards']]
    return reasons, review, max(PRIMARY, key=severity) if reasons else None


def _follow(cases, rows):
    reasons = []
    for arm in 'AX':
        group = [r for r in rows if r['job']['variant'] == arm]
        if any(r['slo'] is False for r in group):
            reasons.append(arm+'_rate_quality')
        if any(r[k]['errors'] for r in group for k in ('metrics', 'warmup')):
            reasons.append(arm+'_errors')
    for case, c in cases.items():
        if all(t['cpu_ms_gib' if case == 'closed' else 'cpu'] > 5 for t in c['changes']):
            reasons.append(case+'_cpu_increase')
        if all(t['mib_s'] < -5 for t in c['changes']):
            reasons.append(case+'_rps_loss')
        if len(c['spikes']) == 2:
            reasons.append(case+'_p99')
    return reasons


def evaluate(rows, phase, case=None):
    """Return a JSON-safe result with separate validity and adoption flags."""
    try:
        if [r['job'] for r in rows] != plan(phase, case):
            raise ValueError('missing, duplicate or reordered windows')
        previous = 0
        for row in rows:
            sent, received = row['window_ns']['sent'], row['window_ns']['received']
            if type(sent) is not int or type(received) is not int or not previous < sent < received:
                raise ValueError('duplicate or overlapping windows')
            previous = received
        names = {'primary': PRIMARY, 'follow': FOLLOW, 'diag': ('closed',), 'isolate': (case,)}
        cases = {k: _case(rows, phase, k) for k in names[phase]}
        review, width = None, None
        if phase == 'primary':
            reasons, review, width = _primary(cases)
        elif phase == 'follow':
            reasons = _follow(cases, rows)
        else:
            reasons = ['diagnostic_only']
        resources = _resource_review(cases) if phase in ('primary', 'follow') else []
        return _json(dict(valid=True, passed=not reasons, reasons=reasons, cases=cases,
                          isolate_case=width, resource_review=resources, connection_review=review))
    except (KeyError, IndexError, TypeError, ValueError, ArithmeticError, AttributeError) as exc:
        return dict(valid=False, passed=False, reasons=['invalid_scores'], cases={}, error=str(exc),
                    isolate_case=None, resource_review=[], connection_review=None)
