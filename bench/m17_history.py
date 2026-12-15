"""Recompute M16's connection rates and return-cycle deltas without any traffic."""
import csv
import json
from math import isclose
from pathlib import Path
from statistics import median
import tomllib

from experiment import digest
from m8_report import require
from m16_drain import validate as validate_retention
from m16_report import replay


ROOT = Path(__file__).parent/'results/m16'
METRICS = ('first_use', 'first_use_per_s', 'first_use_per_10k_ok', 'first_use_per_call',
           'repeat_calls', 'repeat_call_pct')


def ratio(n, d):
    return n/d if d else None


def rates(ok, calls, first, seconds):
    require(all(type(i) is int and i >= 0 for i in (ok, calls, first)) and
            first <= calls and ok <= calls and seconds > 0, 'origin counts')
    return dict(first_use=first, first_use_per_s=first/seconds,
                first_use_per_10k_ok=ratio(10000*first, ok), first_use_per_call=ratio(first, calls),
                repeat_calls=calls-first, repeat_call_pct=ratio(100*(calls-first), calls))


def sample(row):
    m, u = row['metrics'], row['upstream']
    s, = row['instances']
    cfg = tomllib.loads(s['config'])['upstream']['api']
    require(m['ok'] == m['started'] == u['calls'] == u['h1'] > 0
            and not (m['errors'] or m['missed'] or m['timeouts'] or cfg['retries']),
            'incomplete or repeated delivery')
    boundary = {}
    for k in ('before', 'after'):
        ports, = row['established_'+k]
        require(ports == sorted(set(ports)) and s[k]['active_requests'] == 0, 'boundary')
        boundary[k] = dict(established=len(ports), local_ports=ports, active_requests=0,
                           pool_idle=None, upstream_in_flight=None)
    boundary['common_local_ports'] = len(set(boundary['before']['local_ports']) &
                                          set(boundary['after']['local_ports']))
    return dict(case=row['job']['case'], block=row['job']['block'], ok=m['ok'],
                window_ns=row['window_ns'], seconds=m['seconds'], warmup=row['warmup_origin'],
                boundaries=boundary, calls=u['calls'], configured_retries=cfg['retries'],
                retries_observed=None, send_attempts=None, connect_attempts=None, connect_errors=None,
                accepts=None, pool_hits=None, lifetime_calls_per_connection=None,
                **rates(m['ok'], u['calls'], u['connections'], m['seconds']))


def compare(rows):
    blocks = []
    for i in range(1, 5):
        trial = [r for r in rows if r['block'] == i]
        require(len(trial) == 3 and {r['arm'] for r in trial} == {'A1', 'A2', 'B'}, 'block')
        values = {r['arm']: {k:r[k] for k in METRICS} for r in trial}
        x, y, b = (values[k] for k in ('A1', 'A2', 'B'))
        a = values['A'] = {k:(x[k]+y[k])/2 for k in METRICS}
        delta = {k:b[k]-a[k] for k in METRICS}
        aa = {k:abs(x[k]-y[k]) for k in METRICS}
        blocks.append(dict(block=i, values=values, difference=delta, absolute_aa=aa,
                           change_pct={k:ratio(100*delta[k], a[k]) for k in METRICS},
                           aa_pct={k:ratio(100*aa[k], a[k]) for k in METRICS}))

    def center(series):
        return None if None in series else median(series)

    result = {f:{k:center([block[f][k] for block in blocks]) for k in METRICS}
              for f in ('difference', 'absolute_aa', 'change_pct', 'aa_pct')}
    result['values'] = {arm:{k:median(b['values'][arm][k] for b in blocks) for k in METRICS}
                        for arm in ('A', 'B')}
    key = 'first_use_per_10k_ok'
    return dict(blocks=blocks, median=result, increased_above_aa=[
        b['block'] for b in blocks if b['difference'][key] > b['absolute_aa'][key]])


def retention(data):
    validate_retention(data)
    require(data['plan']['rounds'] == 24, 'retention coverage')
    out = {}
    keys = ('Pss', 'Pss_Anon', 'Pss_File')
    for arm in 'AB':
        r = data[arm]
        points = {'start':r['start'], **{str(i):r['rounds'][i-1]['idle'] for i in (6,12,18,24)},
                  'end':r['end']}
        out[arm] = dict(points={label:dict(kib=v['kib'], fds=v['fds'],
                            origin_peers=v['held_by_origin'], inbound_permits=v['status']['active_requests'])
                            for label, v in points.items()})
        for key, a, b in [('late_change_kib', '12', '24'), ('close_change_kib', '24', 'end'),
                          ('end_minus_start_kib', 'start', 'end')]:
            out[arm][key] = {k:points[b]['kib'][k]-points[a]['kib'][k] for k in keys}
    out['end_B_minus_A_kib'] = {k:out['B']['points']['end']['kib'][k] -
                                  out['A']['points']['end']['kib'][k] for k in keys}
    out['growth_B_minus_A_kib'] = {k:out['B']['end_minus_start_kib'][k] -
                                     out['A']['end_minus_start_kib'][k] for k in keys}
    return out


def history():
    sources = {name:digest(ROOT/name) for name in
               ('primary.json', 'primary-summary.json', 'samples.csv', 'retention.json')}
    hashes = {name:h for h,name in (l.split() for l in (ROOT/'SHA256SUMS').read_text().splitlines())}
    require(all(hashes[k] == v for k,v in sources.items()), 'M16 capture changed')
    previous = replay(ROOT/'primary.json')
    require(previous == json.loads((ROOT/'primary-summary.json').read_text()), 'M16 replay')
    data = json.loads((ROOT/'primary.json').read_text())
    rows = [sample(r) for r in data['rows'] if r['job']['group'] == 'primary']
    with (ROOT/'samples.csv').open() as src:
        csv_rows = [r for r in csv.DictReader(src) if r['case'] in ('wide', 'closed')]
    require(len(rows) == 24, 'primary coverage')
    controls = set()
    for row, raw, tab in zip(rows, data['rows'][2:], csv_rows, strict=True):
        arm = raw['job']['variant']
        if arm == 'A':
            key = row['case'], row['block']
            arm = 'A2' if key in controls else 'A1'
            controls.add(key)
        row['arm'] = arm
        require((tab['case'], int(tab['block']), tab['arm']) == (row['case'], row['block'], arm)
                and row['ok'] == int(tab['ok']) and row['calls'] == int(tab['origin_calls'])
                and row['first_use'] == int(tab['new'])
                and row['boundaries']['after']['established'] == int(tab['idle_after'])
                and abs(row['seconds']-float(tab['seconds'])) <= 5.1e-7, 'CSV mismatch')
    cases = {case:compare([r for r in rows if r['case'] == case]) for case in ('closed', 'wide')}
    require(isclose(cases['wide']['median']['change_pct']['first_use'],
                    previous['performance']['cases']['wide']['median']['new']), 'M16 new metric')
    old = json.loads((ROOT/'retention.json').read_text())
    require(old['plan']['binaries'] == {k:data['meta']['executable'][k]['sha256'] for k in 'AB'},
            'retention binary mismatch')
    return dict(schema='m17-history', sha256=sources, definitions=dict(
        first_use='M16 origin handle() increments on the first non-stats request per socket.',
        first_use_per_10k_ok='10000 * first_use / verified successes in the same window.',
        repeat_call_pct='100 * (calls - first_use) / calls. Counts warm survivors on subsequent use.',
        boundaries='ESTABLISHED sockets outside the CPU window. Ports can be reused. Lifetimes censored.',
        window='Origin counter differences bracket the timed client window. Warmup recorded separately.',
        retention='M16 had 24 cycles without separate warmup. End follows fixture closure and 30 ms idle.',
        missing='Null denotes unobserved counters or undefined ratios. Zero baseline uses difference.'),
        rows=rows, cases=cases, retention=retention(old))


if __name__ == '__main__':
    print(json.dumps(history(), indent=2, allow_nan=False))
