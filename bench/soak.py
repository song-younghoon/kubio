"""Continuous, verified loopback HTTPS proxy run. One pool per server."""
import argparse
from scope import LEGACY, guard
from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

import connections as conn
from experiment import checkpoint, digest, environment, exclusive, passed, restore, stamp
from run import DATA, EXE_SHA, HERE, TYPE, compile_tools, process, sha


def verify(row, proto, planned):
    if (row['ok'] + row['errors'] + row['missed'] != planned or
            not 0 <= row['timeouts'] <= row['errors'] or row['planned'] != planned):
        raise ValueError('inconsistent totals')
    if row['ok'] and (row['tls_version'], row['protocol'], row['alpn']) != (
            'TLS 1.3', 'HTTP/1.1' if proto == 'h1' else 'HTTP/2.0',
            'http/1.1' if proto == 'h1' else 'h2'):
        raise ValueError('protocol mismatch')


def verify_pool(sample, cfg):
    seconds = cfg['interval_s']
    planned = cfg['rate'] * seconds
    intervals = sample['intervals']
    if len(intervals) != cfg['count']:
        raise ValueError('incomplete continuous measurement')
    for i, row in enumerate(intervals):
        if row['interval_index'] != i or row['seconds'] != seconds:
            raise ValueError('out of sequence')
        verify(row, cfg['proto'], planned)
    total = sample['total']
    verify(total, cfg['proto'], planned * len(intervals))
    if not total['reused'] or total['seconds'] < seconds * len(intervals):
        raise ValueError('no reuse or shortened measurement')
    for field in ('ok','missed','errors','timeouts','reused'):
        if sum(r[field] for r in intervals) != total[field]:
            raise ValueError(f'interval mismatch for {field}')
    return [i+1 for i,r in enumerate(intervals) if not passed(r, planned)]


def drive(folder, proc, port, cfg, journal):
    interval = cfg['interval_s']
    duration = interval * cfg['count']
    args = ['taskset','-c',','.join(map(str, cfg['affinity'][2:-1])), folder/'load',
            '-url',f'https://127.0.0.1:{port}/api', '-host',conn.HOST, '-ca', folder/'ca.pem',
            '-proto',cfg['proto'], '-concurrency','32', '-sha256',sha(DATA), '-type',TYPE,
            '-max-bytes','1024', '-pid',str(proc.pid), '-rate',str(cfg['rate']),
            '-max-rss-kib',str(cfg['max_rss_kib']), '-intervals', journal,
            '-interval',f'{interval}s', '-warmup',f"{cfg['warmup_s']}s", '-duration',f'{duration}s']
    result = subprocess.check_output(args, timeout=duration + cfg['warmup_s'] + 10)
    return json.loads(result)


def exercise(folder, server, bins, cfg, upstream, record, journal):
    http, https = conn.ports(2)
    filename, text = conn.config(server, http, https, upstream, capacity=True)
    file = folder/filename
    file.write_text(text)
    cmd = [bins[server], 'run', '--config' if server=='caddy' else '-c',file]
    ctx = conn.context(folder,'http/1.1')
    try:
        with process(cmd, folder, cfg['affinity'][:2]) as proc:
            for _ in range(400):
                if proc.poll() is not None:
                    raise RuntimeError((folder/'server.log').read_text()[-1000:])
                try:
                    with closing(conn.connect(https,ctx)) as client:
                        conn.get(client, '/api')
                        res = client.getresponse()
                        assert res.version == 11 and res.status == 200
                        assert res.getheader('Content-Type') == TYPE and not res.getheader('Content-Encoding')
                        assert res.getheader('Content-Length') == '1024' and res.read(1025) == DATA
                    break
                except ConnectionRefusedError:
                    time.sleep(.005)
            else:
                raise TimeoutError('startup')
            record['total'] = drive(folder,proc,https,cfg,journal)
    finally:
        if journal.exists():
            record['intervals'] = [json.loads(line) for line in journal.read_bytes().splitlines(keepends=True)
                                   if line.endswith(b'\n')]


def run(args):
    cpus = sorted(os.sched_getaffinity(0))[:6]
    assert len(cpus)>=4
    bins = {k:Path(os.environ[k.upper()]).resolve() for k in LEGACY}
    assert digest(bins['caddy']) == EXE_SHA
    certs = args.cert_dir.resolve()
    if not certs.is_relative_to(Path(os.environ['TMPDIR']).resolve()):
        raise ValueError('use a fresh test certificate directory under TMPDIR')
    if not certs.exists():
        certs.mkdir(mode=0o700)
        conn.openssl(certs)
    cfg = environment(bins,cpus,[HERE/p for p in ('soak.py','run.py','connections.py','backend.go',
                                                 'experiment.py','load.go','../tests/tls.py')])
    quick = not args.continuous
    cfg.update(proto=args.proto, rate=args.rate, certificate_sha256=digest(certs/'leaf.pem'),
               body_sha256=sha(DATA), body_bytes=1024, concurrency=32, max_rss_kib=262144,
               compression=False, access_log=False, tier='short' if quick else 'continuous', repeats=2 if quick else 1,
               interval_s=2 if quick else 60, count=2 if quick else 30,
               warmup_s=1 if quick else 15)
    result = restore(args.output, cfg, args.resume)
    order = [(rep, name) for rep in range(cfg['repeats']) for name in list(bins)[::(-1)**rep]]
    if len(result['rows']) > len(order):
        raise ValueError('unexpected duplicates')
    for i, record in enumerate(result['rows']):
        if (record['repeat'],record['server']) != order[i] or verify_pool(record,cfg) != record['failed_intervals']:
            raise ValueError('invalid checkpoint')
    if result.get('active'):
        # Never concatenate two partial pools. Preserve unfinished minutes for diagnosis.
        partial = result.pop('active')
        file = args.output.parent/partial['journal']
        if file.exists():
            partial['intervals'] = [json.loads(line) for line in file.read_bytes().splitlines(keepends=True)
                                    if line.endswith(b'\n')]
        result.setdefault('interrupted',[]).append(partial)
    checkpoint(args.output,result)
    with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as tmp:
        folder = Path(tmp)
        for name in ['ca.pem','leaf.pem','leaf.key']:
            (folder/name).symlink_to(certs/name)
        compile_tools(folder)
        with process([folder/'backend'],folder,cpus[-1:]) as backend:
            addr = backend.stdout.readline().decode().strip()
            assert addr.startswith('127.0.0.1:')
            for rep, server in order[len(result['rows']):]:
                index = len(result.get('interrupted',[]))
                path = args.output.with_name(f'{args.output.name}.{server}.{rep}.{index}.jsonl')
                record = dict(started_utc=stamp(), server=server, repeat=rep, journal=path.name)
                result['active'] = record
                checkpoint(args.output,result)
                print(server, cfg['tier'], args.proto, record['started_utc'], flush=True)
                try:
                    exercise(folder,server,bins,cfg,int(addr.split(':')[1]),record,path)
                    record.update(finished_utc=stamp(),failed_intervals=verify_pool(record,cfg))
                    result['rows'].append(result.pop('active'))
                    print(server, 'failed intervals', record['failed_intervals'],flush=True)
                finally:
                    checkpoint(args.output,result)
    result['complete'] = True
    checkpoint(args.output,result)


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--proto',choices=['h1','h2'],default='h1')
    p.add_argument('--rate',type=int,default=10000)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--quick',action='store_false',dest='continuous',help='4s twice per server (default)')
    mode.add_argument('--continuous',action='store_true',help='stability milestone only, 30m per server')
    p.set_defaults(continuous=False)
    p.add_argument('--resume',action='store_true')
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--cert-dir',type=Path,required=True)
    args = guard(p, "continuous")
    if not 1 <= args.rate <= 10000 or args.resume != args.output.is_file():
        p.error('use 1..10000 RPS and a new output or --resume an existing checkpoint')
    with exclusive():
        run(args)
