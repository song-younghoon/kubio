"""Reproduce scoped, content-checked loopback measurements. Linux x86_64 only."""
import argparse
from contextlib import contextmanager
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
import time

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


def parity(port):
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
    row = json.loads(sp.check_output(args, timeout=WARMUP+DURATION+10))
    total = row['ok']+row['missed']+row['errors']
    row.update(extra, server=name, case=case, rate=rate, repeat=rep, cpu_us_per_ok=(row['server_cpu_s']*1e6/row['ok'] if row['ok'] else None),
               slo=bool(rate and row['ok'] and row['p99_ms']<=10 and (row['missed']+row['errors'])<=.001*total))
    print(name,case,rate,round(row['rps']),round(row['p99_ms'],3),row['errors'],row['missed'],flush=True)
    assert row['ok'] and row['errors'] <= .05*total, row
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


def run(folder):
    env = dict(os.environ, GOTMPDIR=str(folder), GOCACHE=str(Path(os.environ['TMPDIR'])/'gocache'))
    for name in ['load','backend']:
        sp.run(['go','build','-o',folder/name,HERE/(name+'.go')],check=True,env=env)
    (folder/'public').mkdir()
    for file, data in [('file.txt',DATA),('big.txt',DATA*1024)]:
        (folder/'public'/file).write_bytes(data)
    result = dict(platform=platform.platform(),cpu=capture('lscpu').split('Model name:')[-1].splitlines()[0].strip(),
                  affinity=CPUS,fd_limit=resource.getrlimit(resource.RLIMIT_NOFILE),go=capture('go','version'),
                  rust=capture('rustc','--version'),caddy=capture(BINS['caddy'],'version'),protocol='h1 keep-alive',
                  warmup_s=WARMUP,measurement_s=DURATION,repeats=REPEAT,concurrency=32,
                  executable={k:{'bytes':v.stat().st_size,'sha256':sha(v.read_bytes())} for k,v in BINS.items()},rows=[])
    rows = result['rows']

    def save():
        result['summary_min_median_max'] = summary(rows)
        OPTIONS.output.write_text(json.dumps(result,indent=2)+'\n')

    with process([folder/'backend'],folder,CPUS[-1:]) as backend:
        origin = backend.stdout.readline().decode().strip()
        assert origin.startswith('127.0.0.1:')
        for name in BINS:
            with serve(name,folder,origin) as (_,port,_,_):
                observed = parity(port)
                assert observed == result.setdefault('parity',observed), (observed,result['parity'])
        print('Parity OK',flush=True)
        rows.append(measure(folder,backend.pid,int(origin.split(':')[1]),'direct','proxy',0,0))
        save()

        def pair(cases,rate):
            for rep in range(REPEAT):
                for name in list(BINS)[::(-1)**rep]:
                    with serve(name,folder,origin) as (proc,port,startup,rss):
                        for case in cases:
                            rows.append(measure(folder,proc.pid,port,name,case,rate,rep,startup_ms=startup,idle_rss_kib=rss))
                            save()

        pair(OPTIONS.cases,0)
        controlled = [case for case in OPTIONS.cases if case in ('static','proxy')]
        if OPTIONS.sweep and controlled:
            rates = [5000,10000,20000,40000,80000,160000]
            for rate in rates:
                pair(controlled,rate)
                if all(any(not r['slo'] for r in rows if r['case']==c and r['server']==s and r['rate']==rate)
                       for c in controlled for s in BINS):
                    break
            result['slo_rates'] = {}
            for case in controlled:
                highest = {}
                for server in BINS:
                    candidates = [r for r in rows if r['case']==case and r['server']==server]
                    highest[server] = max([0]+[rate for rate in rates if sum(
                        r['rate']==rate and r['slo'] for r in candidates)==REPEAT])
                result['slo_rates'][case] = highest
                common = int(.8*min(highest.values()))
                if common:
                    pair([case],common)
                save()


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--formal',action='store_true')
    p.add_argument('--sweep',action='store_true')
    p.add_argument('--cases',nargs='+',choices=CASES,default=['fixed','static','proxy'])
    p.add_argument('--output',type=Path,required=True)
    OPTIONS = p.parse_args()
    if OPTIONS.output.exists():
        p.error('choose a new output file')
    WARMUP,DURATION,REPEAT = (15,60,5) if OPTIONS.formal else (.5,1,2)
    CPUS = sorted(os.sched_getaffinity(0))[:6]
    assert len(CPUS)>=4 and platform.machine()=='x86_64'
    BINS = {'kubio':Path(os.environ['KUBIO']).resolve(),'caddy':Path(os.environ.get('CADDY') or shutil.which('caddy')).resolve()}
    assert sha(BINS['caddy'].read_bytes()) == EXE_SHA, 'expected official Caddy v2.11.9 linux amd64'
    with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as tmp:
        run(Path(tmp))
