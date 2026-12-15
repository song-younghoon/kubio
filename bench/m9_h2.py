"""Unscored NGINX h2 diagnostic. Only the per-worker upstream idle limit varies."""
import argparse
from collections import Counter
from pathlib import Path
import select
import signal
import sys
import tempfile
import time

from experiment import checkpoint, digest, exclusive, restore, stamp
import m8
from m8_server import IP, observe, parity, ports, process, ready, secure, stats
from plan import PROFILES, RESERVE
import products

LIMITS = (16, 32, 32, 16)
BUDGET, WARMUP, DURATION, REPEATS = PROFILES['quick']
# Readiness and TLS parity use no User-Agent. Only the Go client provides one.
# Never log the value. On worker shutdown NGINX flushes buffered records.
LOG = """log_format streams '$pid $connection $remote_port $http2 $status';
    access_log streams.log streams buffer=32k if=$http_user_agent;"""


def instrument(config, limit):
    for expected in ('access_log off;', 'keepalive 16;', 'worker_processes 2;'):
        if config.count(expected) != 1:
            raise ValueError(f'unexpected NGINX template, expected {expected}')
    return config.replace('access_log off;', LOG).replace('keepalive 16;', f'keepalive {limit};')


def distribution(lines, workers, expected):
    """One log entry per completed h2 stream. Include idle workers in totals."""
    totals = Counter(dict.fromkeys(workers, 0))
    sockets = Counter()
    for line in lines:
        pid, connection, port, h2, status = line.split()
        if pid not in totals or (h2, status) != ('h2', '200'):
            raise ValueError('unexpected worker, protocol or status')
        totals[pid] += 1
        sockets[pid, connection, port] += 1
    if not sockets or sum(totals.values()) != expected:
        raise ValueError(f'expected {expected} upstream requests, logged {sum(totals.values())}')
    return dict(worker_requests=dict(totals), client_connections=len(sockets),
                completed_streams=[dict(pid=pid, connection=connection, client_port=port, count=n)
                                   for (pid, connection, port), n in sockets.items()])


def sample(folder, cfg, row, bins, scoped):
    certs = m8.work()/'m8-certs'
    with process([bins['rust']], folder, m8.ORIGIN, scoped) as backend:
        if not select.select([backend.stdout], [], [], 3)[0]:
            raise TimeoutError('origin startup')
        address = backend.stdout.readline().decode().strip()
        assert address.startswith(IP + ':')
        origin = int(address.split(':')[1])
        row['backend_info'] = observe(backend.pid, m8.ORIGIN, scoped)
        http, tls = ports(2)
        cmd = products.configure('nginx', folder, http, tls, address, certs)
        path = folder/'nginx.conf'
        path.write_text(instrument(path.read_text(), row['idle_per_worker']))
        row['config_sha256'] = digest(path)
        with process(cmd, folder, m8.PROXY, scoped, nginx=True) as proxy:
            ready(proxy, http)
            row['parity'] = parity(http, origin)
            before = stats(origin)
            row['tls'] = secure(tls, certs)
            after = stats(origin)
            assert after['calls']-before['calls'] == after['h1']-before['h1'] == 2
            row['product_info'] = observe(proxy.pid, m8.PROXY, scoped)
            children = Path(f'/proc/{proxy.pid}/task/{proxy.pid}/children')
            workers = children.read_text().split()
            assert len(workers) == 2
            m8.load(folder, cfg, row, bins, tls, proxy.pid, backend.pid, origin, scoped)
            assert workers == children.read_text().split()
    metrics, upstream = row['metrics'], row['upstream']
    assert proxy.returncode == 0 and metrics['server']['processes'] == 3
    assert metrics['alpn'] == 'h2' and metrics['errors'] == metrics['missed'] == 0
    assert upstream['h1'] == upstream['calls'] >= metrics['ok']
    with (folder/'streams.log').open() as records:
        row['distribution'] = distribution(records, workers, upstream['calls'])
    row['origin_reuse'] = 1 - upstream['connections']/upstream['calls']


def run(output):
    start = time.monotonic()
    cfg = dict(profile='quick', phase='compare', servers=['nginx'], cases=['h2'], backend='rust',
               backend_cpus=[2], repeat=REPEATS, warmup=WARMUP, duration=DURATION, rate=0)
    data = restore(output, dict(schema='m9-nginx-h2', cfg=cfg, command=sys.argv[1:],
                                idle_per_worker=LIMITS, complete=False), False)
    with exclusive():
        previous = signal.signal(signal.SIGALRM, m8.expire)
        signal.setitimer(signal.ITIMER_REAL, BUDGET - RESERVE - (time.monotonic()-start))
        try:
            with tempfile.TemporaryDirectory(dir=m8.work()) as temp:
                meta, bins = m8.preflight(cfg, Path(temp))
            data['meta'] = meta
            meta['inputs'][Path(__file__).name] = digest(__file__)
            meta['accounting'] = ('Worker, completed streams and upstream counts include warmup. '
                                  'The load generator metrics exclude it. Peak parallel streams unmeasured.')
            base = meta['templates']['nginx']['nginx.conf']
            meta['diagnostic_templates'] = {str(n): instrument(base, n) for n in sorted(set(LIMITS))}
            for i, limit in enumerate(LIMITS):
                job = dict(product='nginx', case='h2', backend='rust', backend_cpus=2,
                           rate=0, repeat=i//2)
                data['pending'] = row = dict(job=job, started=stamp(), idle_per_worker=limit)
                data['elapsed_s'] = time.monotonic()-start
                checkpoint(output, data)
                with tempfile.TemporaryDirectory(dir=m8.work()) as folder:
                    sample(Path(folder), cfg, row, bins, meta['scope'])
                row['finished'] = stamp()
                data['rows'].append(data.pop('pending'))
                print(limit, row['distribution']['worker_requests'], row['upstream'],
                      round(row['metrics']['rps']), flush=True)
            data['complete'] = True
        except BaseException as error:
            data['error'] = repr(error)
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
            data['elapsed_s'] = time.monotonic()-start
            checkpoint(output, data)
            print('elapsed', round(data['elapsed_s'], 3))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    load = len(LIMITS) * (WARMUP + DURATION)
    estimate = load + 2 * len(LIMITS) + RESERVE + 2
    print(f'quick {len(LIMITS)} samples {LIMITS}, {load}s load, ~{estimate}s including '
          f'startup/checks/shutdown/log audit, budget {BUDGET}s', flush=True)
    if estimate > BUDGET:
        parser.error('over budget')
    if not args.dry_run:
        if not args.output:
            parser.error('provide a new --output path')
        run(args.output)
