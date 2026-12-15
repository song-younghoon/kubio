"""Unscored Kubio h2 diagnostic with the isolated m9_peer.patch build."""
import argparse
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time

from experiment import checkpoint, digest, exclusive, restore, stamp
import m8
from plan import PROFILES, RESERVE, matrix

BUDGET, WARMUP, DURATION, REPEATS = PROFILES['quick']


def sample(folder, cfg, row, bins, scoped):
    m8.execute(folder, cfg, row, bins, scoped, None)
    peers = json.loads((folder/'peer.json').read_text())
    metrics, upstream = row['metrics'], row['upstream']
    assert metrics['alpn'] == 'h2' and metrics['errors'] == metrics['missed'] == 0
    assert peers and len({p['connection'] for p in peers}) == len(peers)
    for p in peers:
        assert len(p['threads']) == len(m8.PROXY)
        p['count'] = sum(p['threads'])
        assert p['count'] > 0
    workers = [sum(p['threads'][i] for p in peers) for i in range(len(m8.PROXY))]
    row['distribution'] = dict(client_connections=len(peers), sockets=peers, worker_requests=workers)
    assert sum(workers) == sum(p['count'] for p in peers) == upstream['calls'] == upstream['h1']
    assert upstream['calls'] >= metrics['ok']
    row['origin_reuse'] = 1 - upstream['connections']/upstream['calls']


def run(output):
    start = time.monotonic()
    os.environ['KUBIO'] = str(m8.work()/'peer')
    cfg = dict(profile='quick', phase='peer', servers=['kubio'], cases=['h2'], backend='rust',
               backend_cpus=[2], repeat=REPEATS, warmup=WARMUP, duration=DURATION, rate=0)
    data = restore(output, dict(schema='m9-kubio-h2', cfg=cfg, command=sys.argv[1:],
                                complete=False), False)
    with exclusive():
        previous = signal.signal(signal.SIGALRM, m8.expire)
        signal.setitimer(signal.ITIMER_REAL, BUDGET - RESERVE - (time.monotonic()-start))
        try:
            with tempfile.TemporaryDirectory(dir=m8.work()) as temp:
                meta, bins = m8.preflight(cfg, Path(temp))
            data['meta'] = meta
            for source in (Path(__file__), Path(__file__).with_suffix('.patch')):
                meta['inputs'][source.name] = digest(source)
            meta['accounting'] = ('Socket, first handler poll per thread and origin counts include '
                                  'warmup. Client metrics exclude it. Thread indices are local to '
                                  'each run. Task migration and peak parallel streams unmeasured.')
            for job in matrix(cfg):
                data['pending'] = row = dict(job=job, started=stamp())
                data['elapsed_s'] = time.monotonic()-start
                checkpoint(output, data)
                with tempfile.TemporaryDirectory(dir=m8.work()) as folder:
                    sample(Path(folder), cfg, row, bins, meta['scope'])
                row['finished'] = stamp()
                data['rows'].append(data.pop('pending'))
                print(row['distribution'], row['upstream'], flush=True)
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
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    load = REPEATS * (WARMUP + DURATION)
    estimate = load + 2 * REPEATS + RESERVE + 2
    print(f'quick Kubio peer h2 c32, {REPEATS} samples, {load}s load, ~{estimate}s including '
          f'startup/checks/shutdown, budget {BUDGET}s', flush=True)
    if estimate > BUDGET:
        parser.error('over budget')
    if not args.dry_run:
        run(args.output)
