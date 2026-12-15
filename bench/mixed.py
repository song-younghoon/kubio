"""Short loopback-only comparison with slow readers, 1 MiB files and a small API."""
import argparse
from scope import LEGACY
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import resource
import shutil
import socket
import statistics
import subprocess as sp
import tempfile
import threading
import time

import run as base

READERS = 8
REQUESTS_PER_READER = 3
CHUNK = 8192
READ_DELAY = .006
SMALL_RATE = 2000
MAX_RSS_KIB = 262144


def load(folder, pid, port, case, duration_ms, warmup_ms=0):
    path, body = base.CASES[case]
    large = case == 'large'
    cpu = base.CPUS[3] if large else base.CPUS[2]
    args = ['taskset', '-c', str(cpu), folder / 'load',
            '-url', f'http://127.0.0.1:{port}{path}', '-pid', str(pid),
            '-duration', f'{duration_ms}ms', '-warmup', f'{warmup_ms}ms',
            '-concurrency', '4' if large else '16',
            '-rate', '0' if large else str(SMALL_RATE),
            '-sha256', base.sha(body), '-type', base.TYPE, '-max-rss-kib', str(MAX_RSS_KIB)]
    result = json.loads(sp.check_output(args, timeout=9))
    if not result['ok'] or result['errors'] > .05 * (result['ok'] + result['errors']):
        raise RuntimeError(result)
    return result


def slow_reader(port, barrier):
    path, body = base.CASES['large_proxy']
    expected = hashlib.sha256(body).digest()
    started = time.monotonic()
    with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=3)) as conn:
        conn.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        conn.sock.settimeout(3)
        conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32768)
        conn.sock.connect(('127.0.0.1', port))
        for n in range(REQUESTS_PER_READER):
            conn.request('GET', path, headers={'Host': 'localhost'})
            response = conn.getresponse()
            assert response.status == 200 and response.getheader('Content-Type') == base.TYPE
            assert response.getheader('Content-Length') == str(len(body))
            digest = hashlib.sha256()
            count = 0
            while data := response.read(CHUNK):
                if n == 0 and count == 0:
                    barrier.wait(timeout=4)
                digest.update(data)
                count += len(data)
                if time.monotonic() - started > 12:
                    raise TimeoutError('slow reader exceeded time limit')
                time.sleep(READ_DELAY)
            assert digest.digest() == expected and count == len(body)
    return time.monotonic() - started


def slo(row):
    return row['p99_ms'] <= 10 and row['errors'] + row['missed'] <= .001 * (
        row['ok'] + row['errors'] + row['missed'])


def exercise(folder, server, origin, rep):
    with base.serve(server, folder, origin) as (proc, port, startup, idle):
        row = dict(server=server, repeat=rep, startup_ms=startup, idle_rss_kib=idle)
        row['api_before'] = load(folder, proc.pid, port, 'proxy', 1000, 500)
        barrier = threading.Barrier(READERS + 1)
        with ThreadPoolExecutor(READERS + 1) as pool:
            slow = [pool.submit(slow_reader, port, barrier) for _ in range(READERS)]
            barrier.wait(timeout=5)
            large = pool.submit(load, folder, proc.pid, port, 'large', 1500, 250)
            time.sleep(.1)
            row['api_during'] = load(folder, proc.pid, port, 'proxy', 1000, 250)
            # Reject a run if the small-API window did not overlap both other loads.
            assert not large.done() and not any(job.done() for job in slow)
            row['file'] = large.result()
            row['slow_seconds'] = [job.result() for job in slow]
        row['slow_proxy_mib_s'] = READERS * REQUESTS_PER_READER / max(row['slow_seconds'])
        row['peak_rss_kib'] = max(row['api_during']['peak_rss_kib'], row['file']['peak_rss_kib'])
        row['api_after'] = []
        row['recovery_ms'] = None
        started = time.monotonic()
        for _ in range(6):
            probe = load(folder, proc.pid, port, 'proxy', 500)
            row['api_after'].append(probe)
            if slo(probe):
                row['recovery_ms'] = (time.monotonic()-started)*1000
                break
        row['api_p99_ms'] = row['api_during']['p99_ms']
        row['api_slo_met'] = slo(row['api_during'])
        row['file_mib_s'] = row['file']['mib_s']
        print(server, rep, 'file MiB/s', round(row['file_mib_s'], 1), 'api p99 ms',
              round(row['api_p99_ms'], 3), 'RSS KiB', row['peak_rss_kib'],
              'recovery window ms', row['recovery_ms'], flush=True)
        return row


def compare(folder, output):
    env = dict(os.environ, GOTMPDIR=str(folder), GOCACHE=str(Path(os.environ['TMPDIR']) / 'gocache'))
    for name in ['load', 'backend']:
        sp.run(['go', 'build', '-o', folder/name, base.HERE/(name+'.go')], check=True, env=env)
    (folder/'public').mkdir()
    (folder/'public/file.txt').write_bytes(base.DATA)
    (folder/'public/big.txt').write_bytes(base.CASES['large'][1])
    result = dict(platform=platform.platform(), cpu=base.capture('lscpu').split('Model name:')[-1].splitlines()[0].strip(),
                  affinity=base.CPUS, fd_limit=resource.getrlimit(resource.RLIMIT_NOFILE),
                  go=base.capture('go', 'version'), rust=base.capture('rustc', '--version'),
                  caddy=base.capture(base.BINS['caddy'], 'version'), protocol='h1 keep-alive',
                  mode='quick', slow_readers=READERS, slow_requests_per_reader=REQUESTS_PER_READER,
                  chunk_bytes=CHUNK, sleep_s=READ_DELAY, api_rate=SMALL_RATE, max_rss_kib=MAX_RSS_KIB,
                  executable={k: dict(bytes=v.stat().st_size, sha256=base.sha(v.read_bytes()))
                              for k, v in base.BINS.items()}, rows=[])
    with base.process([folder/'backend'], folder, base.CPUS[-1:]) as backend:
        origin = backend.stdout.readline().decode().strip()
        assert origin.startswith('127.0.0.1:')
        for server in base.BINS:
            with base.serve(server, folder, origin) as (_, port, _, _):
                observed = base.parity(port)
                assert observed == result.setdefault('parity', observed)
        result['direct'] = load(folder, backend.pid, int(origin.split(':')[1]), 'proxy', 1000, 500)
        for rep in range(2):
            for server in list(base.BINS)[::(-1)**rep]:
                result['rows'].append(exercise(folder, server, origin, rep))
                output.write_text(json.dumps(result, indent=2) + '\n')
    result['summary_min_median_max'] = {}
    for server in base.BINS:
        values = {}
        for key in ('file_mib_s', 'slow_proxy_mib_s', 'api_p99_ms', 'peak_rss_kib', 'recovery_ms'):
            series = [r[key] for r in result['rows'] if r['server'] == server]
            values[key] = ([min(series), statistics.median(series), max(series)]
                           if None not in series else None)
        result['summary_min_median_max'][server] = values
    output.write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    options = parser.parse_args()
    if options.output.exists():
        parser.error('choose a new output file')
    base.CPUS = sorted(os.sched_getaffinity(0))[:6]
    assert len(base.CPUS) == 6 and platform.machine() == 'x86_64'
    base.BINS = {
        'kubio': Path(os.environ['KUBIO']).resolve(),
        'caddy': Path(os.environ.get('CADDY') or shutil.which('caddy')).resolve(),
    }
    assert tuple(base.BINS) == LEGACY
    assert base.sha(base.BINS['caddy'].read_bytes()) == base.EXE_SHA
    os.sched_setaffinity(0, base.CPUS[4:5])
    with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as directory:
        compare(Path(directory), options.output)
