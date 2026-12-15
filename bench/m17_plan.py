"""Frozen M17 schedules and numerical gates, excluding calibration and diagnostics.

Measurement identity, buffer/permit return, headroom and the causes of resource
changes require separate review. A numerical pass alone cannot authorize adoption.
"""
from fractions import Fraction
from hashlib import sha256
from math import isclose, isfinite
from statistics import median

from m13_audit import client
from m15_plan import _check_window, _json
from m16_plan import _resource_review


PRIMARY = ('wide', 'closed')
FOLLOW = ('closed', 'rate', 'h2x1', 'h2x4')
BODY_HASH = {n: sha256(b'0123456789abcdef'*(n//16)).hexdigest() for n in (1024, 65536)}
RULES = {
    'cases': 'Primary H=wide 128 x 1 KiB, D=closed 32 x 64 KiB. '
             'Isolate uses the same sizes. All follow-up cases use 1 KiB.',
    'valid': 'One second warmup, three seconds measured (two in follow), ordered distinct '
             'windows. Verify ticket counts, merged histograms, sockets and origin calls. '
             'Zero errors, misses, retries and timeouts in primary and isolation.',
    'reference': 'Per metric A=(A1+A2)/2, AA=100*abs(A2-A1)/A, delta=100*(B/A-1). '
                 'If a denominator is zero, use absolute-unit differences across the '
                 'whole series for that metric. Never mix percentages and counts.',
    'minimum': 'Require at least one of H CPU us/ok or D CPU ms/GiB saving > max(5%, '
               'its AA median), >=3/4 wins and median saving against each of A1 and A2.',
    'challenge': 'Explore H CPU saving >=5%, D CPU/GiB saving >=10%, separate from minimum.',
    'guard': 'Hold if either case has median CPU increase or effective throughput loss '
             '> max(3%, corresponding AA median), four CPU increases, or >=2 p99 > 2*A.',
    'connections': 'Use post-warmup origin accepts per 10000 verified successes. '
                   'First-use sockets can cross a window boundary. Reuse=100*(calls-first)/calls. '
                   'Investigate H when B-A > abs(A2-A1) in >=3 blocks. Do not adopt '
                   'unexplained recurring connection, memory or resource regressions.',
    'quality': 'At 12000/s require each measured p99 <=10 ms from scheduled arrival '
               'and 1000*(misses+failures) <= 24000. Hold on A failure, reject on B '
               'quality failure or new errors.',
    'follow': 'Per case hold for CPU >+5% in both pairs, throughput <-5% in both '
              'pairs, or p99 >2*A in both pairs. Flag direction reversals.',
    'isolate': 'On valid performance failure only, suggest the guarded case first, '
               'then greatest adverse change relative to its guard. Caller selects '
               'the most informative case. One ABC/CBA, C is reduced. Diagnostic only.',
}


def body_bytes(phase, case):
    return 65536 if case == 'closed' and phase in ('primary', 'isolate') else 1024


def plan(phase, case=None):
    def job(i, c, v):
        return dict(variant=v, case=c, block=i, group=phase, reverse=False)

    if phase == 'primary' and case is None:
        return [job(i, c, v) for i, order in enumerate(('AAB', 'BAA', 'BAA', 'AAB'), 1)
                for c in (PRIMARY if i % 2 else PRIMARY[::-1]) for v in order]
    if phase == 'follow' and case is None:
        return [job(i, c, v) for c in FOLLOW
                for i, order in enumerate(('AB', 'BA'), 1) for v in order]
    if phase == 'isolate' and case in PRIMARY:
        return [job(i, case, v) for i, order in enumerate(('ABC', 'CBA'), 1) for v in order]
    raise ValueError('invalid M17 phase or isolation case')


def connections(ok, calls, new, first, seconds):
    """Count accepts, not connector attempts or successful pool checkouts.

    'first' counts sockets carrying a first request in this window. A socket
    may have been accepted earlier or may close without carrying a request.
    'reuse' measures repeated requests at the origin, not client pool hits.
    """
    if (any(type(n) is not int or n < 0 for n in (ok, calls, new, first)) or first > calls
            or type(seconds) not in (int, float) or not isfinite(seconds) or seconds <= 0):
        raise ValueError('invalid connection sample')
    return dict(new=Fraction(new), new_per_s=Fraction(new)/Fraction(str(seconds)),
                new_per_10k=Fraction(10000*new, ok) if ok else None,
                new_per_call=Fraction(new, calls) if calls else None,
                first=Fraction(first), first_per_10k=Fraction(10000*first, ok) if ok else None,
                reuse=Fraction(100*(calls-first), calls) if calls else None)


def _values(row):
    j, m = row['job'], row['metrics']
    phase, case = j['group'], j['case']
    duration = 2 if phase == 'follow' else 3
    size = body_bytes(phase, case)
    sockets = []
    for x, elapsed, origin in [(row['warmup'], 1, row['warmup_origin']),
                               (m, duration, row['upstream'])]:
        _check_window(x, case, elapsed)
        sockets.append(client(x, case, elapsed, row['targets']))
        if (x['body_bytes'] != size or x['verified_bytes'] != size*x['ok']
                or x['sha256'] != BODY_HASH[size]):
            raise ValueError('incorrect body, length or verification count')
        if origin['calls'] != origin['h1'] or not x['ok'] <= origin['calls'] <= x['started']:
            raise ValueError('missing origin calls, retry or invalid accepts')
        counts = connections(x['ok'], origin['calls'], origin['connections'], origin['first'], x['seconds'])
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


def _compare(blocks, trial='B', ref='A'):
    keys = blocks[0][ref].keys()

    def absolute_keys(reference):
        return [k for k in keys if any(b[reference][k] == 0 for b in blocks)]

    def change(delta, base, absolute):
        return delta if absolute else 100*delta/base

    def compare(reference, absolute):
        return [{k: change(b[trial][k]-b[reference][k], b[reference][k], k in absolute) for k in keys}
                for b in blocks]

    def medians(changes):
        return {k: median(x[k] for x in changes) for k in keys}

    absolute = absolute_keys(ref)
    changes = compare(ref, absolute)
    higher = ('rps', 'mib_s', 'reuse')
    improved = {k: sum(c[k] > 0 if k in higher else c[k] < 0 for c in changes) for k in keys}
    spikes = [dict(block=i, candidate_ms=b[trial]['p99'], baseline_ms=b[ref]['p99'])
              for i, b in enumerate(blocks, 1) if b[trial]['p99'] > 2*b[ref]['p99']]
    out = dict(changes=changes, median=medians(changes), improved=improved,
               spikes=spikes, absolute_units=absolute)
    if 'A1' in blocks[0]:
        aa = {}
        for k in keys:
            gaps = [change(abs(b['A2'][k]-b['A1'][k]), b['A'][k], k in absolute) for b in blocks]
            aa[k] = dict(values=gaps, median=median(gaps), max=max(gaps))
        units = {a: absolute_keys(a) for a in ('A1', 'A2')}
        out.update(aa=aa, sensitivity={a: medians(compare(a, units[a])) for a in units},
                   sensitivity_absolute_units=units,
                   thresholds={k: max(3, aa[k]['median']) for k in ('cpu', 'cpu_ms_gib', 'rps', 'mib_s')})
    else:
        out['reversals'] = [k for k in keys if changes[0][k]*changes[1][k] < 0]
    return out


def _case(rows, phase, case):
    blocks = [{} for _ in range(4 if phase == 'primary' else 2)]
    for row in rows:
        job = row['job']
        if job['case'] == case:
            b = blocks[job['block']-1]
            key = job['variant']
            if phase == 'primary' and key == 'A':
                key = 'A2' if 'A1' in b else 'A1'
            b[key] = _values(row)
    if phase == 'primary':
        for b in blocks:
            b['A'] = {k: (b['A1'][k]+b['A2'][k])/2 for k in b['A1']}
    if phase == 'isolate':
        return dict(blocks=blocks, pairs={f'{a}/{b}': _compare(blocks, a, b)
                                        for a, b in [('B', 'A'), ('C', 'A'), ('C', 'B')]})
    return dict(blocks=blocks, **_compare(blocks))


def _primary(cases):
    qualifiers, reasons = [], []
    for case, c in cases.items():
        key, goal = ('cpu', 5) if case == 'wide' else ('cpu_ms_gib', 10)
        saving = -c['median'][key]
        threshold = max(5, c['aa'][key]['median'])
        consistent = all(c['sensitivity'][a][key] < 0 for a in ('A1', 'A2'))
        qualifies = saving > threshold and c['improved'][key] >= 3 and consistent
        c['gain'] = dict(metric=key, saving=saving, threshold=threshold, sensitivity_ok=consistent,
                         qualified=qualifies, goal=goal, goal_met=saving >= goal)
        if qualifies:
            qualifiers.append(case)
        guards = []
        ratios = {}
        for metric, sign, suffix in [(key, 1, '_cpu_increase'), ('mib_s', -1, '_rps_loss')]:
            ratio = max(0, sign*c['median'][metric])/c['thresholds'][metric]
            ratios[metric] = ratio
            if ratio > 1:
                guards.append(case+suffix)
        if all(t[key] > 0 for t in c['changes']):
            guards.append(case+'_cpu_all')
        if len(c['spikes']) >= 2:
            guards.append(case+'_p99')
        ratios['p99'] = max(0, sorted(t['p99'] for t in c['changes'])[-2])/100
        c.update(guards=guards, loss_ratios=ratios)
        reasons.extend(guards)
    if not qualifiers:
        reasons.append('cpu_minimum')

    def severity(case):
        c = cases[case]
        return bool(c['guards']), max(c['loss_ratios'].values())

    return reasons, qualifiers, max(PRIMARY, key=severity) if reasons else None


def _connections_review(c):
    key = 'new_per_10k'
    changes = [b['B'][key]-b['A'][key] for b in c['blocks']]
    gaps = [abs(b['A1'][key]-b['A2'][key]) for b in c['blocks']]
    flags = [i for i, (d, g) in enumerate(zip(changes, gaps, strict=True), 1) if d > g]
    return dict(metric=key, changes=changes, gaps=gaps, blocks=flags, required=len(flags) >= 3)


def _follow(cases, rows):
    reasons = []
    for arm in 'AB':
        group = [r for r in rows if r['job']['variant'] == arm]
        if any(r['slo'] is False for r in group):
            reasons.append(arm+'_rate_quality')
        if any(r[k]['errors'] for r in group for k in ('metrics', 'warmup')):
            reasons.append(arm+'_errors')
    for case, c in cases.items():
        if all(t['cpu'] > 5 for t in c['changes']):
            reasons.append(case+'_cpu_increase')
        if all(t['mib_s'] < -5 for t in c['changes']):
            reasons.append(case+'_rps_loss')
        if len(c['spikes']) == 2:
            reasons.append(case+'_p99')
    return reasons


def evaluate(rows, phase, case=None):
    """Verify one complete phase and return a JSON-safe numerical verdict."""
    try:
        if [r['job'] for r in rows] != plan(phase, case):
            raise ValueError('missing, duplicate or reordered windows')
        previous = 0
        for row in rows:
            sent, received = row['window_ns']['sent'], row['window_ns']['received']
            if type(sent) is not int or type(received) is not int or not previous < sent < received:
                raise ValueError('duplicate or overlapping windows')
            previous = received
        names = PRIMARY if phase == 'primary' else FOLLOW if phase == 'follow' else (case,)
        cases = {k: _case(rows, phase, k) for k in names}
        qualifiers, width, connections_review = [], None, None
        if phase == 'primary':
            reasons, qualifiers, width = _primary(cases)
            connections_review = _connections_review(cases['wide'])
        elif phase == 'follow':
            reasons = _follow(cases, rows)
        else:
            reasons = ['diagnostic_only']
        review = [] if phase == 'isolate' else _resource_review(cases)
        return _json(dict(valid=True, passed=not reasons, reasons=reasons, cases=cases,
                          qualifiers=qualifiers, cpu_gain=bool(qualifiers), isolate_case=width,
                          challenge=phase == 'primary' and all(c['gain']['goal_met'] for c in cases.values()),
                          resource_review=review, connection_review=connections_review))
    except (KeyError, IndexError, TypeError, ValueError, ArithmeticError, AttributeError) as exc:
        return dict(valid=False, passed=False, reasons=['invalid_scores'], cases={}, error=str(exc),
                    qualifiers=[], cpu_gain=False, challenge=False, isolate_case=None,
                    resource_review=[], connection_review=None)
