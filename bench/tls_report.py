"""Check matched TLS captures, including resumption counts, and report medians."""
from collections import defaultdict
import json
from math import isclose
from pathlib import Path
from statistics import median
import sys

from run import EXE_SHA
from tls_bench import validate


def series(data):
    if not data.get('complete') or data['reference'] or data['profile']:
        raise ValueError('expected a completed instrumented trial')
    if data['executable']['caddy']['sha256'] != EXE_SHA:
        raise ValueError('unexpected Caddy')
    modes = [('default',m) for m in ('full','resume','reuse')] + [('p256','full')]
    plan = [dict(group=g,mode=m,clients=n,repeat=i,server=s)
            for g,m in modes for n in (1,4) for i in range(data['repeats'])
            for s in ('kubio','caddy')[::(-1)**i]]
    rows = data['rows']
    if not len(rows) == len(plan) == data['expected_rows']:
        raise ValueError('missing TLS samples')
    validate(rows,plan,False)
    groups = defaultdict(list)
    for r in rows:
        if not r['ok'] or r['seconds'] < data['measurement_s'] or not isclose(r['rps'],r['ok']/r['seconds']):
            raise ValueError('invalid rate')
        if not isclose(r['cpu_us_per_ok'], r['server_cpu_s']*1e6/r['ok']):
            raise ValueError('invalid CPU cost')
        groups[r['group'],r['mode'],r['clients'],r['server']].append(r)
    return groups


def compare(before,after):
    for k in ('leaf_sha256','tls','alpn','affinity','inputs','body_sha256','certificate_key','repeats',
              'openssl','python','measurement_s','warmup_s','rss_limit_kib','generator_limit_kib'):
        if before[k] != after[k]:
            raise ValueError(f'different {k}')
    if before['executable']['kubio']['sha256'] != after['previous_sha256']:
        raise ValueError('baseline hash mismatch')
    both = [series(d) for d in (before,after)]
    print('trial group mode lanes server rps min max cpu_us p99_ms errors resumed fallback hrr')
    for label, data in zip(('before','after'),both):
        for k,rs in data.items():
            rates = [r['rps'] for r in rs]
            print(label,*k,*[round(fn(rates),1) for fn in (median,min,max)],
                  round(median(r['cpu_us_per_ok'] for r in rs),2),
                  median(r['latency']['total']['p99_ms'] for r in rs),
                  *[sum(r[field] for r in rs) for field in ('errors','resumed','fallback_full','hrr')])


if __name__ == '__main__':
    compare(*(json.loads(Path(p).read_text()) for p in sys.argv[1:]))
