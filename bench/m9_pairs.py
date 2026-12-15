"""Audit M9 controls and optional L2 trial. Pair within repetitions, always B versus A."""
import argparse
import json
from datetime import datetime
from math import isclose, isfinite
from pathlib import Path
import re
import sys
from statistics import median

from m8 import CLIENT, ORIGIN, PROXY
from m8_report import audit, parity, require
from m9 import ORIGIN_SMT, jobs, local_config
from products import PINS
from run import sha

FIELDS = ('rps', 'cpu_us_per_ok', 'p99_ms')
COUNTS = ('errors', 'missed')


def read_controls(path):
    data = json.loads(path.read_text())
    if 'resume' in data:
        resume = data['resume']
        def part(suffix, key):
            raw = path.with_name(path.stem + suffix).read_bytes()
            require(sha(raw) == resume[key], 'resume checksum ' + key)
            return json.loads(raw)

        src, tail = part('-interrupted.json', 'source'), part('-tail.json', 'tail')
        require(not src['complete'] and tail['complete'] and src['pending']['job'] == tail['rows'][0]['job']
                and resume['reused'] == len(src['rows']) and data['rows'] == src['rows'] + tail['rows'],
                'resumed rows')
        require(src['cfg'] == data['cfg'] == dict(tail['cfg'], time_budget=data['cfg']['time_budget'])
                and src['elapsed_s'] + tail['elapsed_s'] <= data['elapsed_s']
                and all(src['meta'][k] == tail['meta'][k] == data['meta'][k] for k in
                        ('cpu_sets', 'scope', 'executable', 'templates', 'inputs')), 'resumed conditions')
    span = datetime.fromisoformat(data['updated']) - datetime.fromisoformat(data['started_utc'])
    if span.total_seconds() > data['cfg']['time_budget']:
        print(f"{path.name}: wall {span.total_seconds():.0f}s exceeds budget including interruption, "
              "historical diagnostics only", file=sys.stderr)
    return data


def hashes(meta, names):
    for name in names:
        binary = meta['executable'][name]
        require(binary['bytes'] > 0 and re.fullmatch('[0-9a-f]{64}', binary['sha256']), name)
        if name in PINS:
            require(binary['sha256'] == PINS[name]['sha256'], name + ' pin')
        if name in ('kubio', 'nginx', 'baseline'):
            require(binary['sha256'] == meta['versions'][name]['sha256'], name + ' version')


def controls(data):
    cfg, meta, rows = data['cfg'], data['meta'], data['rows']
    require(data['schema'] == 'm9-controls' and data['complete'] and 'pending' not in data
            and 0 < data['elapsed_s'] <= cfg['time_budget'], 'unfinished or expired controls')
    require(cfg == dict(profile='quick', phase='compare', servers=['kubio','nginx'], cases=['a1'],
                        backend='rust', backend_cpus=[2,4], warmup=1, duration=5, repeat=2, rate=0,
                        time_budget=180) and [r['job'] for r in rows] == list(jobs(False)), 'control plan')
    cpus = meta['cpu_sets']
    require(cpus == dict(product=PROXY, client=CLIENT, origin=ORIGIN, origin_smt=ORIGIN_SMT)
            and meta['concurrency'] == [1,32], 'control affinity')
    hashes(meta, ('kubio', 'diag', 'load', 'rust', 'nginx', 'caddy'))
    require(meta['executable']['kubio']['sha256'] != meta['executable']['diag']['sha256'], 'diag build')
    templates = meta['templates']
    require(templates['local']['kubio.toml'] == local_config(templates['kubio']['kubio.toml']), 'local')
    for row in rows:
        j, m = row['job'], row['metrics']
        name, kind = j['product'], j['kind']
        roles = ['server', 'client']
        require(row['client_info']['cpus'] == CLIENT, 'client affinity')
        if name != 'direct':
            require(row['product_info']['cpus'] == PROXY, 'proxy affinity')
            require(row['configs'].keys() == templates['local' if kind == 'local' else name].keys()
                    and all(re.fullmatch('[0-9a-f]{64}', v) for v in row['configs'].values()), 'configs')
        if kind == 'local':
            require('upstream' not in row and 'origin' not in m, 'local with origin')
        else:
            parity(row)
            require(row['backend_info']['cpus'] == sorted(ORIGIN_SMT[:j['backend_cpus']]), 'origin affinity')
            u = row['upstream']
            require(u['calls'] == u['h1'] >= m['ok'] and 0 <= u['connections'] < u['calls'], 'upstream')
            if name != 'direct':
                roles.append('origin')
        if kind == 'profile':
            d, u = row['diagnostics'], row['origin_lifetime']
            # The origin counts a socket only once it receives a request.
            require(d['client_requests'] == u['calls'] and d['dial_successes'] >= u['connections']
                    and d['slot_select'] >= d['slot_immediate'] + d['slot_queued'] + d['slot_rejected']
                    and len(d['workers']) == 2 and row['profile']['text_samples'] > 0, 'diagnostics')
        require(m['protocol'] == 'HTTP/1.1' and not m['alpn'] and not m['tls_version'], 'control protocol')
        require(type(m['ok']) is int and m['ok'] >= m['reused'] > 0 and m['seconds'] >= cfg['duration']
                and isclose(m['rps'], m['ok']/m['seconds']) and isclose(m['mib_s'], m['rps']/1024)
                and m['errors'] == m['timeouts'] == m['missed'] == m['planned'] == 0
                and 0 < m['p50_ms'] <= m['p95_ms'] <= m['p99_ms'] < float('inf'), 'control metrics')
        require(m['server_cpu_s'] == m['server']['cpu_s']
                and m['server']['processes'] == (3 if name == 'nginx' else 1), 'server CPU')
        for role in roles:
            a = m[role]
            require(a['samples'] > 0 and not a['churn'] and isfinite(a['cpu_s']) and a['cpu_s'] > 0
                    and bool(a['cgroup']) == meta['scope'], role + ' accounting')
        if meta['scope']:
            require(len({m[k]['cgroup'] for k in roles}) == len(roles), 'shared scope')


def trial(data, ref):
    cfg, meta = data['cfg'], data['meta']
    require(data['schema'] == 'm8' and cfg['phase'] == 'trial' and cfg['profile'] == 'quick'
            and cfg['duration'] == 5 and cfg['repeat'] == 2 and cfg['backend_cpus'] == [2]
            and cfg['backend'] == 'rust' and cfg['rate'] == 12000
            and {'a1','rate','h2'} <= set(cfg['cases']), 'trial plan')
    audit(data)
    hashes(meta, ('baseline', 'kubio', 'load', 'rust'))
    bins = meta['executable']
    require(bins['baseline'] == ref['executable']['kubio']
            and bins['baseline']['sha256'] != bins['kubio']['sha256']
            and all(bins[k] == ref['executable'][k] for k in ('load','rust')), 'trial builds')
    require(all(meta[k] == ref[k] for k in ('platform','cpu','affinity','siblings','scope','max_kib'))
            and meta['cpu_sets'] == dict(product=PROXY, client=CLIENT, origin=ORIGIN)
            and all(r.get('client_info', {}).get('cpus') == CLIENT for r in data['rows']), 'trial environment')
    require(meta['templates']['kubio'] == ref['templates']['kubio']
            and all(meta['inputs'][k] == ref['inputs'][k] for k in ('leaf.pem','ca.pem','load.go','main.rs')),
            'trial inputs')


def pairs(rows, key, names):
    def values(m):
        return dict(rps=m['rps'], cpu_us_per_ok=m['server_cpu_s']*1e6/m['ok'], p99_ms=m['p99_ms'],
                    errors=m['errors'], missed=m['missed'])

    def compare(a, b):
        require(all(isfinite(x[k]) and x[k] > 0 for x in (a,b) for k in FIELDS), 'invalid pair')
        return dict(A=a, B=b, delta_pct={k:100*(b[k]/a[k]-1) for k in FIELDS},
                    delta_count={k:b[k]-a[k] for k in COUNTS})

    samples = {(r['job']['repeat'], r['job'][key]): values(r['metrics']) for r in rows}
    repeats = [compare(*(samples[i,name] for name in names)) for i in (0,1)]
    medians = [{k:median(r[side][k] for r in repeats) for k in (*FIELDS,*COUNTS)} for side in ('A','B')]
    return dict(repeats=repeats, medians=compare(*medians))


def summary(control, candidate=None):
    controls(control)
    result = {}
    for c in (1,32):
        rows = [r for r in control['rows'] if r['job']['concurrency'] == c and r['job']['kind'] in ('A1','A2')]
        item = result[f'A/A c{c}'] = pairs(rows, 'kind', ('A1','A2'))
        item['max_abs_pct'] = {k:max(abs(r['delta_pct'][k]) for r in item['repeats']) for k in FIELDS}
    if candidate is not None:
        trial(candidate, control['meta'])
        for case in candidate['cfg']['cases']:
            rows = [r for r in candidate['rows'] if r['job']['case'] == case]
            result['A/B ' + case] = pairs(rows, 'product', ('baseline','kubio'))
    return result


def display(result):
    print('A1 → A2 or baseline → Kubio     RPS / CPU µs per success / p99 ms    errors / missed')
    for label, item in result.items():
        for tag, row in zip(('AB','BA','median'), [*item['repeats'],item['medians']]):
            print(label, tag, *(f"{row['A'][k]:.6g}→{row['B'][k]:.6g} ({v:+.2f}%)"
                                for k,v in row['delta_pct'].items()),
                  *(f"{row['A'][k]:g}→{row['B'][k]:g} ({v:+g})" for k,v in row['delta_count'].items()))
        if 'max_abs_pct' in item:
            print(label, 'max |Δ|', *(f'{v:.2f}%' for v in item['max_abs_pct'].values()))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('controls', type=Path)
    parser.add_argument('trial', type=Path, nargs='?')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    try:
        result = summary(read_controls(args.controls), json.loads(args.trial.read_text()) if args.trial else None)
    except (KeyError, TypeError, ValueError, OSError) as error:
        parser.error(str(error))
    if args.json:
        print(json.dumps(result, indent=2, allow_nan=False))
    else:
        display(result)
