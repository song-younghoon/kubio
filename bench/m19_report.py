"""M19 predeclared L2 schedules, independent ledger audit and numerical gates.

The controller checks the dry-run, predecessor hashes, L1 and frozen choice of X.
This module can also replay a single phase without authorising deployment.
"""
import argparse
from collections import Counter
from fractions import Fraction
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
from statistics import median

from m8_report import require
from m10_report import check_counts
from m12_audit import resources
from m15_plan import _json
from m15_report import identity
from m16_plan import _resource_review
from m17 import delta
from m17_plan import _compare, connections
from m18_plan import _connections

LIMIT = dict(screen=45, primary=135, follow=90)
PRIMARY = ('closed', 'wide')
HOLDOUT = ('closed', 'h2x1')
EXTRA = ('rate', 'h2x4')
RULES = {
    'valid': 'Fresh processes, disjoint windows, identical templates, binary hashes, verified '
             'bytes, sockets and pooled histograms. No throttling. Direct > proxy peak. '
             'Investigate origin >=1.9 or generator >=3.8 logical CPUs during proxy trials.',
    'screen': '2 KiB x 48, 1+2s. Prefer P if >=2 CPU wins vs L, median CPU <=-2%, '
              'median RPS >=-3%. Also disclose P/A. Otherwise prefer L. With two builds, '
              'advance the only valid challenger. Never use these observations as primary.',
    'primary': '1 KiB x 32 or 128, 1+3s. A=(A1+A2)/2. delta=100*(X/A-1), '
               'AA=100*abs(A2-A1)/A. Use raw differences throughout a series with a zero base. '
               'Require zero errors, timeouts and misses. Require at least one median gain '
               'strictly above max(metric AA median, 3% CPU or 5% RPS), >=3/4 wins '
               'and positive median gain against each control separately.',
    'guards': 'Hold for >3% median CPU increase or RPS loss at either width. Review >=2 p99 '
              'ratios >2 or >=3 increases in accepts/10k exceeding the respective AA gap. '
              'Keep hold pending explanation. Report unused closures/10k and PSS/FD separately.',
    'follow': 'Always measure 64 KiB x 32 and h2 1x32, 0.5+2s. On primary pass also rate '
              'and h2 4x8. Hold per condition for a strict majority with the same regression '
              '(throughput <-5%, CPU >+5%, p99 >2x). Report any p99 >3x separately. '
              'At 12000/s require each measured p99 <=10 ms from scheduled arrival and '
              '1000*(errors+misses) <=24000. Audit response correctness independently.',
    'deployment': 'No numerical result alone authorises adoption. Require L1, complete linked '
                  'comparisons, resource return, compatibility and reproducibility review. '
                  'No general default if same-strip bytes >110% of A. P only by explicit opt-in.',
}


def plan(phase, full=False, arms='ALP'):
    """Scored jobs only, in execution order."""
    def job(block, case, variant):
        return dict(variant=variant, case=case, block=block, group=phase, reverse=False)

    if phase == 'screen' and arms in ('ALP', 'AL', 'AP'):
        orders = ('ALP', 'LPA', 'PAL') if arms == 'ALP' else (arms, arms[::-1])
        return [job(i, 'screen', v) for i, order in enumerate(orders, 1) for v in order]
    if phase == 'primary':
        forward, reverse = ('A1', 'A2', 'X'), ('X', 'A1', 'A2')
        return [job(i, c, v) for i, order in enumerate((forward, reverse, reverse, forward), 1)
                for c in (PRIMARY if i % 2 else PRIMARY[::-1]) for v in order]
    if phase == 'follow':
        result = [job(i, c, v) for c in HOLDOUT
                  for i, order in enumerate(('AX', 'XA', 'XA', 'AX'), 1) for v in order]
        if full:
            result.extend(job(i, c, v) for c in EXTRA
                          for i, order in enumerate(('AX', 'XA'), 1) for v in order)
        return result
    raise ValueError('unknown phase or candidate set')


def jobs(phase, full=False, arms='ALP'):
    calibration = dict(screen=('screen',), primary=PRIMARY, follow=('closed',))
    return [dict(variant='direct', group='calibration', case=c, block=0, reverse=False)
            for c in calibration[phase]] + plan(phase, full, arms)


def _client(m, case, seconds, targets):
    # M13 lane accounting extended to 48 sockets and fractional warmup.
    h2 = case.startswith('h2')
    width = dict(screen=48, wide=128).get(case, 32)
    count = int(case[-1]) if h2 else width
    lanes = count if h2 else 2
    protocol = ('HTTP/2.0', 'h2', 'TLS 1.3') if h2 else ('HTTP/1.1', '', '')
    require((m['protocol'], m['alpn'], m['tls_version']) == protocol and
            seconds <= m['seconds'] < seconds+4, 'protocol or duration')
    planned = int(12000*seconds) if case == 'rate' else 0
    check_counts(m, m['seconds'], planned)
    require(len(m['lanes']) == lanes and len(m['sockets']) == m['client_connections'] == count,
            'socket count')
    hist = Counter()
    for i, lane in enumerate(m['lanes']):
        check_counts(lane, m['seconds'], planned//lanes)
        require(lane['started'] == lane['ok']+lane['errors'], 'lane starts')
        hist.update(lane['histogram'])
        peers = [s for s in m['sockets'] if s['lane'] == i]
        require(lane['port'] == targets[i % 2] and len(peers) == count//lanes and
                all(s['port'] == lane['port'] and s['ok'] > 0 and s['dials'] == 1 and
                    s['peak'] == s['concurrency'] == width//count for s in peers),
                'redial, socket or stream distribution')
        for k in ('ok', 'errors', 'reused'):
            require(lane[k] == sum(s[k] for s in peers), 'socket '+k)
    for k in ('ok', 'started', 'planned', 'errors', 'missed', 'reused', 'timeouts'):
        require(type(m[k]) is int and m[k] == sum(l[k] for l in m['lanes']), 'lane '+k)
    sockets = {(s['port'], s['client_port']) for s in m['sockets']}
    require(dict(hist) == m['histogram'] and len(sockets) == count, 'histogram or sockets')
    return sockets


def _ledger(row, cfg):
    case = row['job']['case']
    medium = cfg['phase'] == 'follow' and case == 'closed'
    size = 65536 if medium else 2048 if case == 'screen' else 1024
    path = '/api/medium' if medium else '/api?screen' if case == 'screen' else '/api'
    body = sha256(b'0123456789abcdef'*(size//16)).hexdigest()
    cmd = row['driver_command']
    width = dict(screen=48, wide=128).get(case, 32)
    args = ['-ports', ','.join(map(str, row['targets'])), '-warmup', f"{cfg['warmup']:g}s",
            '-duration', f"{cfg['duration']:g}s", '-rate', '12000' if case == 'rate' else '0',
            '-concurrency', str(width)]
    if case.startswith('h2'):
        ca = Path(cmd[cmd.index('-ca')+1])
        require(ca.is_absolute() and ca.name == 'ca.pem', 'TLS trust root')
        args.extend(['-ca', str(ca), '-h2-conns', case[-1]])
    elif case == 'screen':
        args.append('-screen')
    elif medium:
        args.append('-medium')
    require(cmd[1:] == args, 'workload command')
    t, events = row['window_ns'], row['origin_events']
    last = 0
    for key in ('initial', 'warm', 'before', 'after'):
        entry = events[key]
        require(last < entry['begin_ns'] <= entry['end_ns'], 'origin sample order')
        last = entry['end_ns']
        o = entry['stats']
        require(0 <= o['connections'] <= o['calls'] == o['h1'] and
                0 <= o['unused'] <= o['closed'] <= o['accepted'] and
                o['connections']+o['unused'] <= o['accepted'], 'cumulative origin counters')
    require(events['before']['end_ns'] <= t['sent'] < t['mid'] < t['received'] <=
            events['after']['begin_ns'], 'origin brackets')
    a, b, c, d = [events[k]['stats'] for k in ('initial', 'warm', 'before', 'after')]
    require(a['calls'] == a['accepted'] == 0 and b['calls'] == c['calls'], 'unaccounted traffic')
    w, m = row['warmup'], row['metrics']
    sockets = []
    for win, duration, lo, hi, key in ((w, cfg['warmup'], a, b, 'warmup_origin'),
                                       (m, cfg['duration'], c, d, 'upstream')):
        sockets.append(_client(win, case, duration, row['targets']))
        origin = row[key]
        require(origin == delta(lo, hi) and all(type(v) is int and v >= 0 for v in origin.values()),
                'origin deltas')
        require(origin['calls'] == origin['h1'] == win['ok'] > 0 and
                origin['first'] <= win['ok'] and origin['unused'] <= origin['closed'] and
                win['errors'] == win['timeouts'] == win['http_503'] == 0, 'response error or retry')
        require(win['body_bytes'] == size and win['verified_bytes'] == size*win['ok'] and
                win['sha256'] == body and hi['method'] == 'GET' and hi['uri'] == path,
                'body, method or path')
    require(sockets[0] == sockets[1] and m['reused'] == m['ok'], 'socket replacement')
    quality = None if case != 'rate' else _quality(m)
    require(row['slo'] is quality and not row.get('error'), 'quality mismatch or failed observation')
    return size


def _quality(m):
    return (m['planned'] == 24000 and m['p99_ms'] <= 10 and
            (m['missed']+m['errors'])*1000 <= m['planned'])


def _audit(row, meta, size):
    resources(row, dict(meta=meta, origin=row['origin']))
    require(row['origin']['info']['cpus'] == sorted(meta['layout']['origin']), 'origin affinity')
    if row['job']['variant'] == 'direct':
        require(not row['processes'] and row['binary'] == 'rust' and
                row['targets'] == [int(row['origin']['addr'].split(':')[1])]*2, 'direct origin')
        return None
    template = identity(row, meta)
    require(('/api/medium' in template['site'][0]['http_exceptions']) == (size == 65536),
            'endpoint exception')
    instance, = row['instances']
    require(not any(k.startswith(('m17_', 'm18_')) for k in instance['after']), 'instrumented build')
    for m, lo, hi in ((row['warmup'], row['prewarm'][0], instance['before']),
                      (row['metrics'], instance['before'], instance['after'])):
        require(hi['active_requests'] == hi['aborted'] == hi['rejected_total'] == 0 and
                hi['connections'] == m['client_connections'] and hi['healthy_targets'] == 1 and
                hi['2xx']-lo['2xx'] == hi['requests_total']-lo['requests_total'] == m['ok'] and
                hi['bytes_total']-lo['bytes_total'] == m['verified_bytes'], 'server ledger')
    proc, = row['processes']
    item, = row['resources']['servers']
    require(proc['pid'] == item['pid'] and item['peak_fds'] <= 4096 and
            row['throttle_before'] == row['throttle_after'] ==
            [dict(nr_throttled=0, throttled_usec=0)], 'resources or throttling')
    for info in (proc['info'], row['origin']['info'], row['client_info']):
        require(info['limits']['quota_cpus'] is None, 'quota')
    template['upstream']['api'].pop('targets')
    for key in ('http_listen', 'https_listen'):
        template['server'].pop(key)
    return template


def _values(row):
    m, r, u = row['metrics'], row['resources'], row['upstream']
    peak = r['peak']['servers']
    values = dict(rps=m['rps'], cpu=row['cpu_us_per_ok'], p50=m['p50_ms'], p99=m['p99_ms'],
                  worst_upper_ms=max(map(int, m['histogram']))/1e6,
                  pss_kib=peak['pss_kib'], fds=peak['fds'])
    require(all(isfinite(v) and v > 0 for v in values.values()) and
            values['p50'] <= values['p99'] <= values['worst_upper_ms'], 'invalid metrics')
    result = {k: Fraction(str(x)) for k, x in values.items()}
    size = m['body_bytes']
    result.update(cpu_ms_gib=result['cpu']*2**30/(1000*size), mib_s=result['rps']*size/2**20,
                  unused=Fraction(u['unused']), unused_per_10k=Fraction(10000*u['unused'], m['ok']))
    result.update(connections(m['ok'], u['calls'], u['connections'], u['first'], m['seconds']))
    return result


def _comparison(blocks, trial='X', ref='A'):
    out = _compare(blocks, trial, ref)
    if 'A1' in blocks[0]:
        # M17 used a different threshold for throughput.
        del out['thresholds']
    else:
        # All pairs, including blocks 3 and 4.
        out['reversals'] = [k for k in out['median'] if
                            min(c[k] for c in out['changes']) < 0 < max(c[k] for c in out['changes'])]
    return out


def _screen(blocks, arms, sizes):
    pairs = {}
    for label in ('L/A', 'P/L', 'P/A'):
        trial, ref = label.split('/')
        if trial in arms and ref in arms:
            pair = pairs[label] = _comparison(blocks, trial, ref)
            pair['size_pct'] = Fraction(100*(sizes[trial]-sizes[ref]), sizes[ref])
    if arms != 'ALP':
        return dict(blocks=blocks, pairs=pairs, selected=arms[-1], selection='single_challenger')
    parent = pairs['P/L']
    prefer = (parent['improved']['cpu'] >= 2 and parent['median']['cpu'] <= -2 and
              parent['median']['rps'] >= -3)
    return dict(blocks=blocks, pairs=pairs, selected='P' if prefer else 'L',
                selection='pgo_over_parent' if prefer else 'prefer_simpler_parent',
                parent_vs_A=pairs['L/A']['median'], pgo_vs_A=pairs['P/A']['median'])


def _primary(cases):
    reasons = []
    for case, result in cases.items():
        gains = result['gains'] = {}
        for key, sign, floor in (('cpu', -1, 3), ('rps', 1, 5)):
            gain = sign*result['median'][key]
            threshold = max(floor, result['aa'][key]['median'])
            consistent = all(sign*v[key] > 0 for v in result['sensitivity'].values())
            gains[key] = dict(gain=gain, threshold=threshold, consistent=consistent,
                              qualified=gain > threshold and result['improved'][key] >= 3 and consistent)
            if gain < -3:
                reasons.append(case+'_'+key+'_regression')
        if len(result['spikes']) >= 2:
            reasons.append(case+'_p99_review')
        result['connections'] = _connections(result, 'new_per_10k')
        result['unused_review'] = _connections(result, 'unused_per_10k')
        if result['connections']['required']:
            reasons.append(case+'_accept_review')
    if not any(g['qualified'] for c in cases.values() for g in c['gains'].values()):
        reasons.append('no_primary_gain')
    return reasons


def _follow(cases, rows):
    reasons = []
    for c, result in cases.items():
        deltas = result['changes']
        counts = dict(cpu=sum(t['cpu'] > 5 for t in deltas), rps=sum(t['rps'] < -5 for t in deltas),
                      p99=len(result['spikes']))
        result['regressions'] = counts
        for key, value in counts.items():
            if value*2 > len(deltas):
                reasons.append(c+'_'+key+'_regression')
        for arm in 'AX':
            values = [b[arm] for b in result['blocks']]
            result.setdefault('ranges', {})[arm] = {
                key: dict(min=min(v[key] for v in values), median=median(v[key] for v in values),
                          max=max(v[key] for v in values))
                for key in ('cpu', 'rps', 'mib_s', 'cpu_ms_gib', 'p99')}
        result['triple_spikes'] = [s['block'] for s in result['spikes']
                                   if s['candidate_ms'] > 3*s['baseline_ms']]
    for row in rows:
        if row['slo'] is False:
            j = row['job']
            reasons.append(f"rate_quality_{j['variant']}_{j['block']}")
    return reasons


def _sample(row):
    m, r, j, u = row['metrics'], row['resources'], row['job'], row['upstream']
    p, = r['servers']
    direct = j['variant'] == 'direct'
    tids = sorted((t for t in p['threads'] if t['name'] == 'tokio-rt-worker'
                   and t['runtime_ns'] > 10**8), key=lambda t: t['tid'])
    # Keep ambiguous TIDs in the raw record. Do not add idle or blocking threads.
    waits = [t['runqueue_ns']/1e6 for t in tids] if not direct and len(tids) == 2 else None
    out = dict(case=j['case'], block=j['block'], arm=j['variant'], protocol=m['protocol'],
               alpn=m['alpn'], sockets=m['client_connections'], streams=max(s['peak'] for s in m['sockets']),
               server_cores=None if direct else row['cores'],
               origin_cores=(p if direct else r['origin'][0])['cpu_s']/m['seconds'],
               client_cores=r['client'][0]['cpu_s']/m['seconds'], wait_ms=waits,
               wait_ms_10k=sum(waits)*10000/m['ok'] if waits else None,
               user_us=p['user_s']*1e6/m['ok'], system_us=p['system_s']*1e6/m['ok'],
               cpu_us=row['cpu_us_per_ok'], pss_kib=r['peak']['servers']['pss_kib'],
               fds=r['peak']['servers']['fds'], new=u['connections'], unused=u['unused'],
               new_per_10k=10000*u['connections']/m['ok'], unused_per_10k=10000*u['unused']/m['ok'],
               mib_s=m['verified_bytes']/2**20/m['seconds'], cpu_ms_gib=p['cpu_s']*1000*2**30/m['verified_bytes'],
               slo=row['slo'])
    out.update({k: m[k] for k in ('seconds', 'planned', 'started', 'ok', 'errors', 'missed', 'timeouts',
                                   'rps', 'p50_ms', 'p99_ms', 'verified_bytes')})
    return out


def _integrity(raw):
    cfg, meta, rows = raw['cfg'], raw['meta'], raw['rows']
    phase = cfg['phase']
    exe = meta['executable']
    layout = meta['layout']
    cpus = [layout[k] for k in ('product', 'origin', 'client')]
    require(list(map(len, cpus)) == [2, 2, 4] and len(set().union(*cpus)) == 8 and
            len({layout['siblings'][str(i)] for group in cpus for i in group}) == 6,
            'CPU layout')
    arms = ''.join(a for a in 'ALP' if a in exe)
    require(arms in ('AL', 'AP', 'ALP') and len({exe[a]['sha256'] for a in arms}) == len(arms),
            'missing or duplicate builds')
    sizes = {a: exe[a]['bytes'] for a in arms}
    require(all(type(v) is int and v > 0 for v in sizes.values()) and
            all(meta.get('sizes', sizes)[k] == v for k, v in sizes.items()), 'size drift')
    choice = None
    if phase != 'screen':
        require(exe['A1'] == exe['A2'] == exe['A'], 'unequal controls')
        choice, = [v for v in arms[1:] if exe[v] == exe['X']]
    full = any(r['job']['case'] == 'rate' for r in rows)
    require(raw['complete'] and 'pending' not in raw and 'error' not in raw and
            0 < raw['elapsed_s'] <= cfg['budget_s'] <= LIMIT[phase] and
            (cfg['warmup'], cfg['duration']) == dict(screen=(1, 2), primary=(1, 3), follow=(0.5, 2))[phase] and
            jobs(phase, full, arms) == cfg['jobs'] == [r['job'] for r in rows], 'incomplete or reordered phase')
    processes, templates = set(), {}
    previous = 0
    for row in rows:
        t = row['window_ns']
        require(previous < row['origin_events']['initial']['begin_ns'] < t['sent'] < t['received'],
                'overlapping windows')
        previous = row['origin_events']['after']['end_ns']
        size = _ledger(row, cfg)
        template = _audit(row, meta, size)
        if template:
            require(template == templates.setdefault(size, template), 'config drift')
        pids = [p['pid'] for role in ('servers', 'origin', 'client') for p in row['resources'][role]]
        require(len(pids) == len(set(pids)) and processes.isdisjoint(pids), 'reused process')
        processes.update(pids)
    return arms, sizes, choice, full


def report(raw):
    """Raise on invalid evidence. Keep all valid measurements, including failed gates."""
    phase, rows = raw['cfg']['phase'], raw['rows']
    arms, sizes, choice, full = _integrity(raw)
    samples = [_sample(r) for r in rows]
    scores = [r for r in samples if r['arm'] != 'direct']
    reasons, headroom = [], {}
    for s in samples:
        c = s['case']
        if s['arm'] == 'direct':
            peak = max(r['rps'] for r in scores if r['case'] == c)
            headroom[c] = s['rps']/peak
            if headroom[c] <= 1:
                reasons.append(c+'_direct_limit')
        elif s['origin_cores'] >= 1.9 or s['client_cores'] >= 3.8:
            reasons.append(f"{c}_{s['arm']}_{s['block']}_saturation_review")

    cases = {}
    for row in rows:
        j = row['job']
        if j['variant'] == 'direct':
            continue
        blocks = cases.setdefault(j['case'], {}).setdefault('blocks', [])
        if j['block'] > len(blocks):
            blocks.append({})
        blocks[-1][j['variant']] = _values(row)

    selection = None
    if phase == 'screen':
        screen = _screen(cases['screen']['blocks'], arms, sizes)
        choice, selection = screen['selected'], screen['selection']
        cases['screen'] = screen
    else:
        for result in cases.values():
            if phase == 'primary':
                for b in result['blocks']:
                    b['A'] = {k: (v+b['A2'][k])/2 for k, v in b['A1'].items()}
            result.update(_comparison(result['blocks']))
        if phase == 'primary':
            reasons.extend(_primary(cases))
        else:
            reasons.extend(_follow(cases, rows))
    return _json(dict(phase=phase, selected=choice, selection=selection,
                      passed=not reasons, reasons=reasons, cases=cases,
                      full_follow=full if phase == 'follow' else None, sizes=sizes,
                      size_within_10pct=sizes[choice]*10 <= sizes['A']*11,
                      direct_over_peak=headroom, samples=samples,
                      resource_review=_resource_review(cases) if phase != 'screen' else []))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', type=Path)
    print(json.dumps(report(json.loads(parser.parse_args().path.read_text())), indent=2, allow_nan=False))
