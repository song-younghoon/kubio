"""Read M8 L3, optionally compare an independently audited M9 L3. No live loads."""
import argparse
import hashlib
import json
from pathlib import Path
import re
from statistics import median

from m8_report import audit, require
from run import DATA, HERE, sha
from scope import PRODUCTS

M8 = HERE / 'results/m8/standard.json'
FIELDS = ('rps', 'cpu_us_per_ok', 'p99_ms')


def group(rows):
    direct = rows[0]['job']['product'] == 'direct'
    samples = []
    for row in rows:
        m, u = row['metrics'], row['upstream']
        origin = m['server'] if direct else m['origin']
        samples.append(dict(
            rps=m['rps'], p99_ms=m['p99_ms'], cpu_us_per_ok=m['server_cpu_s'] * 1e6 / m['ok'],
            ok=m['ok'], errors=m['errors'], missed=m['missed'], slo=row['slo'],
            server_cpu_s=m['server_cpu_s'], origin_cpu_s=origin['cpu_s'], client_cpu_s=m['client']['cpu_s'],
            origin_cpu_pct=100 * origin['cpu_s'] / m['seconds'] / len(row['backend_info']['cpus']),
            client_cpu_pct=100 * m['client']['cpu_s'] / m['seconds'] / len(row['client_info']['cpus']),
            client_reuse_pct=100 * m['reused'] / m['ok'], origin_connections=u['connections'],
            origin_calls=u['calls'], origin_reuse_pct=100 * (1 - u['connections'] / u['calls'])))
    # Calls and new origin connections include warmup. Pool their counts only within this group.
    calls = sum(s['origin_calls'] for s in samples)
    sockets = sum(s['origin_connections'] for s in samples)
    stats = {}
    for key in (*FIELDS, 'origin_cpu_pct', 'client_cpu_pct'):
        v = [s[key] for s in samples]
        stats[key] = [min(v), median(v), max(v)]
    return dict(repeats=samples, min_median_max=stats, origin_calls=calls, origin_connections=sockets,
                origin_reuse_pct=100 * (1 - sockets / calls))


def extract(path):
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if path == M8:
        require(f'{digest}  standard.json' in M8.with_name('SHA256SUMS').read_text().splitlines(),
                'M8 checksum')
    data = json.loads(raw)
    cfg, meta = data['cfg'], data['meta']
    require(data['schema'] == 'm8' and cfg['profile'] == 'standard' and cfg['phase'] == 'compare'
            and cfg['servers'] == list(PRODUCTS) and cfg['backend_cpus'] == [2]
            and cfg['backend'] == 'rust' and cfg['repeat'] == 3 and 'a1' in cfg['cases'],
            'expected four-product Rust L3')
    groups = {}
    for rows in audit(data).values():
        job = rows[0]['job']
        groups[job['case'] + '/' + job['product']] = group(rows)
    hashes = {'payload': sha(DATA), 'production': meta['production_sha256']}
    hashes.update({'binary/' + k: v['sha256'] for k, v in meta['executable'].items()})
    hashes.update({'input/' + k: v for k, v in meta['inputs'].items()})
    for name in PRODUCTS:
        for file, content in meta['templates'][name].items():
            hashes[f'template/{name}/{file}'] = sha(content.encode())
    require(all(re.fullmatch('[0-9a-f]{64}', v) for v in hashes.values()), 'invalid digest')
    machine = {k: meta[k] for k in ('platform','cpu','affinity','siblings','cpu_sets','fd_limit',
                                   'scope','max_kib','cgroup_limits','concurrency')}
    headroom = groups['a1/direct']['min_median_max']['rps'][1] / max(
        groups['a1/' + name]['min_median_max']['rps'][1] for name in PRODUCTS)
    return dict(raw_sha256=digest, cfg=cfg, machine=machine, hashes=hashes, groups=groups,
                direct_over_peak_proxy=headroom)


def compare(old, new):
    for field in ('cfg', 'machine'):
        require(old[field] == new[field], 'different ' + field)
    a, b = old['hashes'], new['hashes']
    changed = [k for k in sorted(a.keys() | b.keys()) if a.get(k) != b.get(k)]
    require(not any(k.startswith('template/') or k == 'payload' for k in changed),
            'different templates or payload')
    delta = {}
    for key in old['groups']:
        before = old['groups'][key]['min_median_max']
        after = new['groups'][key]['min_median_max']
        delta[key] = {k: 100 * (after[k][1] / before[k][1] - 1) for k in FIELDS}
    return dict(changed_hashes=changed, median_delta_pct=delta)


def display(result):
    if 'changed_hashes' in result:
        print('Changed inputs or builds:', ', '.join(result['changed_hashes']) or 'none')
    run = result.get('m9', result['m8'])
    print('Preliminary L3', 'direct / peak proxy', round(run['direct_over_peak_proxy'], 3))
    print('Case/product      RPS    CPU µs/ok  p99 ms  Origin new/calls  Reuse %  Origin CPU%  Client CPU%  Δ% RPS/CPU/p99')
    for key, g in run['groups'].items():
        stats = g['min_median_max']
        rps, cpu, p99 = (stats[k][1] for k in FIELDS)
        delta = result.get('median_delta_pct', {}).get(key, {})
        change = '/'.join(f'{x:+.2f}' for x in delta.values())
        print(f"{key:15} {rps:7.0f} {cpu:10.2f} {p99:7.3f} {g['origin_connections']:7}/{g['origin_calls']:<7} "
              f"{g['origin_reuse_pct']:9.5f} {stats['origin_cpu_pct'][1]:12.1f} "
              f"{stats['client_cpu_pct'][1]:12.1f}  {change}")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('m9', nargs='?', type=Path)
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    result = dict(m8=extract(M8))
    if args.m9:
        result['m9'] = extract(args.m9)
        result.update(compare(result['m8'], result['m9']))
    if args.json:
        print(json.dumps(result, indent=2, allow_nan=False))
    else:
        display(result)
