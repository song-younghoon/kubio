"""Reproduce scoped, content-checked loopback measurements. Linux x86_64 only."""
import argparse
from scope import LEGACY, legacy, guard
from contextlib import contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import statistics
import subprocess as sp
import tempfile
import time

from experiment import checkpoint, environment, exclusive, passed, restore, stamp

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
EXE_SHA = 'a563843e11cbce39c557bd429ebb787d56f49d51d9bbb3292cd9b36b37a60cdf'
DATA = b'0123456789abcdef' * 64
CASES = {'fixed': ('/healthz', b'ok'), 'static': ('/file.txt', DATA),
         'proxy': ('/api', DATA), 'large': ('/big.txt', DATA*1024), 'large_proxy': ('/api/big', DATA*1024)}
TYPE = 'text/plain; charset=utf-8'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def capture(*args):
    return sp.check_output(args, text=True).strip()


@contextmanager
def process(cmd, cwd, cpus):
    env = dict(os.environ, HOME=str(cwd), XDG_DATA_HOME=str(cwd), XDG_CONFIG_HOME=str(cwd),
               GOMAXPROCS=str(len(cpus)))
    with (cwd / 'server.log').open('ab') as log:
        proc = sp.Popen(['taskset', '-c', ','.join(map(str, cpus)), *cmd],
                        stdout=sp.PIPE, stderr=log, env=env, cwd=cwd)
        try:
            yield proc
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except sp.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdout.close()


def request(port, method, path, body=None):
    c = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
    try:
        c.request(method, path, body, headers={'Host':'localhost'})
        r = c.getresponse()
        payload = r.read()
        keys = ['Content-Type', 'Content-Length', 'Content-Encoding', 'Content-Range', 'Accept-Ranges']
        return [r.status, {k:r.getheader(k) for k in keys},len(payload),sha(payload)]
    finally:
        c.close()


def parity(port, name='kubio'):
    legacy(name)
    cases = [('GET', path, None, val) for path,val in CASES.values()]
    cases.extend([('HEAD','/file.txt',None,b''), ('POST','/api/echo?q=%2F','body',b'/api/echo?q=%2F body'),
                  ('GET','/apix',None,b''), ('GET','/missing',None,b'')])
    result = {}
    for method, path, body, expected in cases:
        r = request(port, method, path, body)
        assert r[0] == (404 if path in ('/apix','/missing') else 200) and r[2:] == [len(expected),sha(expected)], (method,path,r)
        if r[0] == 404:
            # Only compare missing-resource status and bytes. No representation.
            r[1] = {}
        else:
            assert r[1]['Content-Type'] == TYPE, (path,r)
        result[method+' '+path] = r
    return result


@contextmanager
def serve(name, bench, origin):
    legacy(name)
    with socket.socket() as s:
        s.bind(('127.0.0.1',0))
        port = s.getsockname()[1]
    template = 'Caddyfile' if name=='caddy' else 'kubio.toml.in'
    cfg = (HERE/template).read_text().replace('PORT', str(port)).replace('ORIGIN',origin)
    file = bench / template
    file.write_text(cfg)
    cmd = [BINS[name],'run','--config' if name=='caddy' else '-c',file]
    start = time.perf_counter()
    with process(cmd, bench, CPUS[:2]) as proc:
        for _ in range(400):
            if proc.poll() is not None:
                raise RuntimeError((bench/'server.log').read_text()[-2000:])
            try:
                assert request(port,'GET','/healthz')[0] == 200
                break
            except OSError:
                time.sleep(.002)
        else:
            raise TimeoutError(name)
        startup = 1000*(time.perf_counter()-start)
        rss = int(Path(f'/proc/{proc.pid}/statm').read_text().split()[1]) * os.sysconf('SC_PAGE_SIZE')//1024
        yield proc,port,startup,rss


def measure(folder, pid, port, name, case, rate, rep, **extra):
    path,body = CASES[case]
    args = ['taskset','-c',','.join(map(str,CPUS[2:-1])), folder/'load',
            '-url',f'http://127.0.0.1:{port}{path}', '-pid',str(pid), '-rate',str(rate),
            '-duration',str(DURATION)+'s','-warmup',str(WARMUP)+'s', '-sha256',sha(body),
            '-type',TYPE, '-concurrency','32', '-max-rss-kib','262144']
    def ticks():
        stat = Path(f'/proc/{ORIGIN_PID}/stat').read_text().rsplit(')', 1)[1].split()
        return int(stat[11]) + int(stat[12])

    started, initial = stamp(), ticks()
    row = json.loads(sp.check_output(args, timeout=WARMUP+DURATION+10))
    row.update(started_utc=started, finished_utc=stamp(),
               origin_cpu_including_warmup_s=(ticks()-initial)/os.sysconf('SC_CLK_TCK'))
    total = row['ok']+row['missed']+row['errors']
    row.update(extra, server=name, case=case, rate=rate, repeat=rep, cpu_us_per_ok=(row['server_cpu_s']*1e6/row['ok'] if row['ok'] else None),
               slo=bool(rate and passed(row, total)))
    print(name,case,rate,round(row['rps']),round(row['p99_ms'],3),row['errors'],row['missed'],flush=True)
    return row


def summary(rows):
    out = {}
    for row in rows:
        group = f"{row['server']} {row['case']} {row['rate']}"
        vals = out.setdefault(group,{})
        for k,v in row.items():
            if type(v) in (int,float) and k not in ('repeat','rate'):
                vals.setdefault(k,[]).append(v)
    return {g:{k:[min(v),statistics.median(v),max(v)] for k,v in fields.items()} for g,fields in out.items()}


def compile_tools(folder):
    for name in ['load', 'backend']:
        sp.run(['go', 'build', '-o', folder/name, HERE/(name+'.go')], check=True,
               env=dict(os.environ, GOTMPDIR=str(folder),
                        GOCACHE=os.environ.get('GOCACHE', str(folder/'gocache'))))


def matrix(plan, repeats):
    """Repeat numbers and order are part of the experiment, including after resume."""
    for step in plan:
        for rep in range(1 if step['servers'] == ['direct'] else repeats):
            for server in step['servers'][::(-1)**rep]:
                for case in step['cases']:
                    yield server, case, step['rate'], rep


def key(row):
    return row['server'], row['case'], row['rate'], row['repeat']


def plan(args):
    steps = [dict(cases=['proxy'], rate=0, servers=['direct'])]
    if not args.scheduled_only:
        steps.append(dict(cases=args.cases, rate=0, servers=list(BINS)))
    if args.sweep:
        for rate in args.rates:
            steps.append(dict(cases=[c for c in args.cases if c in ('static', 'proxy')],
                              rate=rate, servers=list(BINS)))
    return steps


def boundaries(rows, case, rates, repeats):
    return {name: max([0] + [rate for rate in rates if
        sum(r['slo'] for r in rows if (r['server'], r['case'], r['rate']) ==
            (name, case, rate)) == repeats]) for name in LEGACY}


def followup(rows, cases, rates, repeats):
    highs, extra = {}, []
    for case in cases:
        if case in ('static', 'proxy'):
            highs[case] = boundaries(rows, case, rates, repeats)
            common = min(highs[case].values()) * 4 // 5
            if common and common not in rates:
                extra.append(dict(cases=[case], rate=common, servers=list(LEGACY)))
    return highs, extra


def run(folder):
    global ORIGIN_PID
    compile_tools(folder)
    (folder/'public').mkdir()
    for file, data in [('file.txt',DATA),('big.txt',DATA*1024)]:
        (folder/'public'/file).write_bytes(data)
    expected = environment(BINS, CPUS, [HERE/name for name in
        ('run.py', 'experiment.py', 'load.go', 'backend.go', 'Caddyfile', 'kubio.toml.in')])
    expected.update(protocol='h1 keep-alive', warmup_s=WARMUP, measurement_s=DURATION,
                    repeats=REPEAT, concurrency=32, max_rss_kib=262144, plan=plan(OPTIONS),
                    sweep_rates=OPTIONS.rates if OPTIONS.sweep else [], cases=OPTIONS.cases,
                    tier='formal' if OPTIONS.formal else 'quick')
    result = restore(OPTIONS.output, expected, OPTIONS.resume)
    rows = result['rows']
    if rows and result.get('summary_min_median_max') != summary(rows):
        raise ValueError('inconsistent checkpoint')

    def save():
        result['summary_min_median_max'] = summary(rows)
        checkpoint(OPTIONS.output, result)

    def execute(steps):
        order = list(matrix(steps, REPEAT))
        if list(map(key, rows[:len(order)])) != order[:len(rows)]:
            raise ValueError('incomplete, duplicate or out-of-order checkpoint')
        for i, (name, case, rate, rep) in enumerate(order):
            if i < len(rows):
                row = rows[i]
            elif name == 'direct':
                row = measure(folder,backend.pid,int(origin.split(':')[1]),name,case,rate,rep)
            else:
                with serve(name,folder,origin) as (proc,port,startup,rss):
                    row = measure(folder,proc.pid,port,name,case,rate,rep,
                                  startup_ms=startup,idle_rss_kib=rss)
            if i == len(rows):
                rows.append(row)
                save()
            total = row['ok'] + row['errors'] + row['missed']
            if not row['ok'] or row['errors'] > .05*total or (rate and total != rate*DURATION):
                raise RuntimeError(f'unsafe sample at {key(row)}, saved and stopped')

    with process([folder/'backend'],folder,CPUS[-1:]) as backend:
        ORIGIN_PID = backend.pid
        origin = backend.stdout.readline().decode().strip()
        assert origin.startswith('127.0.0.1:')
        for name in BINS:
            with serve(name,folder,origin) as (_,port,_,_):
                observed = parity(port, name)
                assert observed == result.setdefault('parity',observed), (observed,result['parity'])
        print('Parity OK',flush=True)
        save()
        execute(result['plan'])
        if OPTIONS.sweep:
            highs, extra = followup(rows, OPTIONS.cases, OPTIONS.rates, REPEAT)
            result.update(slo_rates=highs, common_plan=extra)
            save()
            execute(result['plan'] + extra)
        if len(rows) != len(list(matrix(result['plan'] + result.get('common_plan', []), REPEAT))):
            raise ValueError('unexpected trailing rows')
        result['complete'] = True
        save()


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--formal',action='store_true')
    p.add_argument('--sweep',action='store_true')
    p.add_argument('--scheduled-only',action='store_true',help='skip closed-loop server runs')
    p.add_argument('--rates',nargs='+',type=int,help='increasing list of explicit sweep points')
    p.add_argument('--cases',nargs='+',choices=CASES,default=['fixed','static','proxy'])
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--resume',action='store_true')
    OPTIONS = guard(p)
    if (OPTIONS.scheduled_only or OPTIONS.rates) and not OPTIONS.sweep:
        p.error('--scheduled-only and --rates require --sweep')
    OPTIONS.rates = OPTIONS.rates or [5000,10000,20000,40000,80000,160000]
    if (sorted(set(OPTIONS.rates)) != OPTIONS.rates or not 1 <= OPTIONS.rates[0]
        or OPTIONS.rates[-1] > 1_000_000 or len(OPTIONS.rates)>16):
        p.error('use 1..16 distinct increasing rates in [1,1000000]')
    if len(set(OPTIONS.cases)) != len(OPTIONS.cases) or (
            OPTIONS.sweep and not set(OPTIONS.cases).intersection(('static','proxy'))):
        p.error('use distinct cases and select static and/or proxy for sweep')
    if OPTIONS.resume != OPTIONS.output.is_file():
        p.error('choose a new output file or --resume an existing checkpoint')
    WARMUP,DURATION,REPEAT = (15,60,5) if OPTIONS.formal else (.5,3,2)
    CPUS = sorted(os.sched_getaffinity(0))[:6]
    assert len(CPUS)>=4 and platform.machine()=='x86_64'
    BINS = {'kubio':Path(os.environ['KUBIO']).resolve(),'caddy':Path(os.environ.get('CADDY') or shutil.which('caddy')).resolve()}
    assert sha(BINS['caddy'].read_bytes()) == EXE_SHA, 'expected official Caddy v2.11.9 linux amd64'
    with exclusive(), tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as tmp:
        run(Path(tmp))
