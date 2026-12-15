"""Frozen M15 crossover schedules and numerical gates.

The controller audits the binaries, mechanism, functional tests, histograms,
resource equivalence and saturation separately. Never pass calibration rows here.
"""
from fractions import Fraction
from math import isfinite
from statistics import median


RULES = {
    'valid': 'Require all fresh ordered windows, including balanced warmup counts. '
             'Reject incomplete, overlapping or inconsistent observations. '
             'Require zero errors, timeouts, 503s and misses in the primary.',
    'reference': 'Per primary block and metric A = (A1+A2)/2, '
                 'AA = 100*abs(A2-A1)/A, delta = 100*(B/A-1).',
    'cpu': 'At 32 require median CPU saving > max(3, median AA CPU), '
           '>=3 CPU wins and positive median saving against each of A1 and A2.',
    'guard': 'At each width hold for median RPS loss or CPU increase > '
             'max(3, respective AA median), or p99 > 2*A in >=2 blocks. '
             'Hold also for any four CPU increases at 128.',
    'throughput': 'Separate claim only at 32 with median RPS gain > '
                  'max(5, median AA RPS) and >=3 RPS wins.',
    'quality': 'At 12000/s require p99 <= 10 ms from scheduled arrival and '
               '1000*(errors+missed) <= 36000 per measured sample. '
               'Hold for A quality failure, reject B quality failure or new errors.',
    'follow': 'Per layout hold for both AB and BA showing CPU increase >5% '
              'or both showing p99 > 2*A. Also hold each h2 layout for both '
              'RPS losses >5%. Never pool across layouts.',
}

PRIMARY = ('closed', 'wide')
FOLLOW = ('rate', 'h2x1', 'h2x4')
CONNECTIONS = dict(closed=32, wide=128, rate=32, h2x1=1, h2x4=4)
METRICS = ('rps', 'cpu', 'p50', 'p99', 'worst_upper_ms', 'pss_kib', 'fds', 'new', 'reuse')


def plan(phase):
    def job(block, case, variant):
        return dict(variant=variant, case=case, block=block, group=phase, reverse=False)

    if phase == 'primary':
        return [job(i, case, v) for i, order in enumerate(('AAB', 'BAA', 'BAA', 'AAB'), 1)
                for case in (PRIMARY if i % 2 else PRIMARY[::-1]) for v in order]
    if phase == 'follow':
        return [job(i, case, v) for case in FOLLOW
                for i, order in enumerate(('AB', 'BA'), 1) for v in order]
    raise ValueError('unknown M15 phase')


def _check_window(m, case, seconds):
    for key in ('ok', 'errors', 'missed', 'timeouts', 'http_503', 'started', 'planned',
                'client_connections'):
        if type(m[key]) is not int or m[key] < 0:
            raise ValueError('invalid count ' + key)
    protocol = ('HTTP/2.0', 'h2', 'TLS 1.3') if case.startswith('h2') else ('HTTP/1.1', '', '')
    if ((m['protocol'], m['alpn'], m['tls_version']) != protocol or
            m['client_connections'] != CONNECTIONS[case] or
            not seconds <= m['seconds'] < seconds+4):
        raise ValueError('wrong protocol, connection count or duration')
    if (not m['ok'] or m['started'] != m['ok'] + m['errors'] or
            m['timeouts'] + m['http_503'] > m['errors']):
        raise ValueError('inconsistent starts or errors')
    if case == 'rate':
        if m['planned'] != 12000*seconds or m['started'] + m['missed'] != m['planned']:
            raise ValueError('unbalanced tickets')
    elif m['planned'] or m['missed']:
        raise ValueError('unexpected tickets or misses')
    if case in PRIMARY and m['errors']:
        raise ValueError('failed primary window')


def _values(row):
    case, m = row['job']['case'], row['metrics']
    _check_window(row['warmup'], case, 1)
    _check_window(m, case, 3)
    quality = None
    if case == 'rate':
        quality = m['p99_ms'] <= 10 and (m['errors'] + m['missed'])*1000 <= m['planned']
    if row['slo'] is not quality or row.get('error'):
        raise ValueError('inconsistent SLO or failed run')
    peak = row['resources']['peak']['servers']
    calls, new = row['upstream']['calls'], row['upstream']['connections']
    if (type(calls) is not int or type(new) is not int or
            not m['ok'] <= calls <= m['started'] or not 0 <= new <= calls):
        raise ValueError('unmatched origin calls')
    values = dict(rps=m['rps'], cpu=row['cpu_us_per_ok'], p50=m['p50_ms'], p99=m['p99_ms'],
                  worst_upper_ms=max(map(int, m['histogram']))/1e6,
                  pss_kib=peak['pss_kib'], fds=peak['fds'])
    if (not all(type(x) in (int, float) and isfinite(x) and x > 0 for x in values.values())
            or not values['p50'] <= values['p99'] <= values['worst_upper_ms']):
        raise ValueError('invalid score')
    # Decide strict thresholds on exact decimal ratios, then serialize as floats.
    result = {k: Fraction(str(x)) for k, x in values.items()}
    result['reuse'] = Fraction(100*(calls-new), calls)
    result['new'] = Fraction(new)
    return result


def _ratio(delta, base):
    return 100*delta/base if base else None


def _summary(values):
    return None if None in values else median(values)


def _medians(changes):
    return {k: _summary([c[k] for c in changes]) for k in METRICS}


def _case(rows, case):
    primary = case in PRIMARY
    blocks = [{} for _ in range(4 if primary else 2)]
    for row in rows:
        j = row['job']
        if j['case'] == case:
            b = blocks[j['block']-1]
            key = j['variant']
            if primary and key == 'A':
                key = 'A2' if 'A1' in b else 'A1'
            b[key] = _values(row)
    if primary:
        for b in blocks:
            b['A'] = {k: (b['A1'][k]+b['A2'][k])/2 for k in METRICS}

    def compare(reference):
        return [{k: _ratio(b['B'][k]-b[reference][k], b[reference][k]) for k in METRICS}
                for b in blocks]

    changes = compare('A')
    center = _medians(changes)
    improved = {k: sum((b['B'][k] > b['A'][k] if k in ('rps', 'reuse')
                        else b['B'][k] < b['A'][k]) for b in blocks) for k in METRICS}
    spikes = [dict(block=i, candidate_ms=b['B']['p99'], baseline_ms=b['A']['p99'])
              for i, b in enumerate(blocks, 1) if b['B']['p99'] > 2*b['A']['p99']]
    result = dict(blocks=blocks, changes=changes, median=center, improved=improved, spikes=spikes)
    if primary:
        aa = {}
        for k in METRICS:
            gaps = [_ratio(abs(b['A2'][k]-b['A1'][k]), b['A'][k]) for b in blocks]
            aa[k] = dict(values=gaps, median=_summary(gaps), max=None if None in gaps else max(gaps))
        thresholds = {k: max(3, aa[k]['median']) for k in ('rps', 'cpu')}
        sensitivity = {a: _medians(compare(a)) for a in ('A1', 'A2')}
        result.update(aa=aa, thresholds=thresholds, sensitivity=sensitivity)
    return result


def _primary(cases):
    c = cases['closed']
    reasons = []
    if -c['median']['cpu'] <= c['thresholds']['cpu']:
        reasons.append('closed_cpu_saving')
    if c['improved']['cpu'] < 3:
        reasons.append('closed_cpu_wins')
    if any(c['sensitivity'][a]['cpu'] >= 0 for a in ('A1', 'A2')):
        reasons.append('closed_cpu_sensitivity')
    for case, result in cases.items():
        if -result['median']['rps'] > result['thresholds']['rps']:
            reasons.append(case+'_rps_loss')
        if result['median']['cpu'] > result['thresholds']['cpu']:
            reasons.append(case+'_cpu_increase')
        if len(result['spikes']) >= 2:
            reasons.append(case+'_p99')
    if all(c['cpu'] > 0 for c in cases['wide']['changes']):
        reasons.append('wide_cpu_all')
    c['thresholds']['throughput'] = max(5, c['aa']['rps']['median'])
    gain = c['median']['rps'] > c['thresholds']['throughput'] and c['improved']['rps'] >= 3
    return reasons, gain


def _follow(cases, rows):
    reasons = []
    for variant in ('A', 'B'):
        samples = [r for r in rows if r['job']['variant'] == variant]
        if any(r['slo'] is False for r in samples):
            reasons.append(variant+'_rate_quality')
        if any(r[window]['errors'] for r in samples for window in ('metrics', 'warmup')):
            reasons.append(variant+'_errors')
    for case, result in cases.items():
        if all(c['cpu'] > 5 for c in result['changes']):
            reasons.append(case+'_cpu_increase')
        if len(result['spikes']) == 2:
            reasons.append(case+'_p99')
        if case.startswith('h2') and all(c['rps'] < -5 for c in result['changes']):
            reasons.append(case+'_rps_loss')
    return reasons


def _json(value):
    if isinstance(value, Fraction):
        return float(value)
    if isinstance(value, list):
        return [_json(x) for x in value]
    if isinstance(value, dict):
        return {k: _json(v) for k, v in value.items()}
    return value


def evaluate(rows, phase):
    """Only complete samples are valid. Neither phase alone authorizes adoption."""
    try:
        if [r['job'] for r in rows] != plan(phase):
            raise ValueError('missing, duplicate or reordered score windows')
        previous = 0
        for row in rows:
            sent, received = row['window_ns']['sent'], row['window_ns']['received']
            if type(sent) is not int or type(received) is not int or not previous < sent < received:
                raise ValueError('duplicate or overlapping windows')
            previous = received
        if phase == 'primary':
            cases = {case: _case(rows, case) for case in PRIMARY}
            reasons, gain = _primary(cases)
        else:
            cases = {case: _case(rows, case) for case in FOLLOW}
            reasons, gain = _follow(cases, rows), False
        return dict(valid=True, passed=not reasons, reasons=reasons, cases=_json(cases),
                    throughput_gain=gain)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        return dict(valid=False, passed=False, reasons=['invalid_scores'], cases={},
                    throughput_gain=False, error=str(exc))
