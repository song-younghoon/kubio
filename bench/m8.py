"""Budgeted M8 comparison. Build all dependencies before starting the clock."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess as sp
import sys
import tempfile
import time

from experiment import checkpoint, digest, environment, exclusive, passed, restore, stamp
from m8_server import HOST, IP, observe, openssl, parity, ports, process, ready, secure, stats
from plan import RESERVE, matrix, parse
from run import DATA, EXE_SHA, HERE, TYPE, sha

CLOCK = time.monotonic
PROXY = [0,1]
CLIENT = [2,3,8,9]
ORIGIN = [5,4]


def work():
    return Path(os.environ['KUBIO_WORK']).resolve()


def preflight(cfg, folder):
    cpus = sorted(os.sched_getaffinity(0))
    topology = {str(i):Path(f'/sys/devices/system/cpu/cpu{i}/topology/thread_siblings_list').read_text().strip()
                for i in cpus}
    groups = [{topology[str(i)] for i in group} for group in (PROXY,CLIENT,ORIGIN)]
    if len(set.union(*groups)) != 6:
        raise RuntimeError('expected six separate physical cores, check CPU layout')
    scoped = bool(shutil.which('systemd-run') and not sp.run(
        ['systemd-run','--user','--scope','--quiet','--unit=kubio-m8-preflight-'+str(os.getpid()),'true'],
        timeout=2).returncode)
    root = work()
    import products
    binaries = dict(load=root/'load', caddy=products.binary('caddy'))
    if digest(binaries['caddy']) != EXE_SHA:
        raise ValueError('expected M7 Caddy')
    files = ['load.go','m8.py','m8_server.py','plan.py','experiment.py','run.py','scope.py']
    for lang in {job['backend'] for job in matrix(cfg)}:
        binaries[lang] = root / ('go-origin' if lang == 'go' else 'origin-target/release/rust-origin')
        files += ['backend.go'] if lang == 'go' else ['rust-origin/src/main.rs','rust-origin/Cargo.lock','rust-origin/Cargo.toml']
    versions, templates = {}, {}
    if cfg['phase']=='sample':
        files += ['m8_profile.py','tls_profile.py','tls_profile.c','m8_alloc.c']
    if cfg['phase'] != 'origins':
        files += ['products.py','../tests/tls.py']
        certs = root / 'm8-certs'
        if not certs.exists():
            certs.mkdir(mode=0o700)
            openssl(certs)
        for key in ['leaf.pem','ca.pem']:
            files.append(certs/key)
        for name in cfg['servers']:
            if name == 'baseline':
                binaries[name] = root/'baseline'
                versions[name] = products.version('kubio', binaries[name])
                continue
            binaries[name] = products.binary(name)
            versions[name] = products.version(name)
            base = folder/name
            base.mkdir()
            products.configure(name,base,18080,18443,'127.0.0.1:19999',certs)
            templates[name] = {f.name:f.read_text().replace(str(base),'$PREFIX').replace(str(certs),'$CERTS')
                               for f in base.iterdir() if f.is_file()}
    meta = environment(binaries,cpus,[HERE/f for f in sorted(files,key=str)])
    meta.update(siblings=topology, scope=scoped, versions=versions, templates=templates,
                cpu_sets=dict(product=PROXY, client=CLIENT, origin=ORIGIN), concurrency=32,
                max_kib=dict(product=262144,origin=262144,client=524288))
    return meta, binaries


def load(folder, cfg, row, binaries, port, pid, backend, origin, scoped):
    case, rate = row['job']['case'], row['job']['rate']
    tls = case in ('h2','tls-h1')
    path, data = ('/api/big', DATA*1024) if case == 'big' else ('/api', DATA)
    cmd = [binaries['load'], '-tree','-pid',str(pid),'-max-rss-kib','262144','-host',HOST,
           '-url',f"http{'s' if tls else ''}://{IP}:{port}{path}",'-type',TYPE,'-sha256',sha(data),
           '-warmup',f"{cfg['warmup']}s",'-duration',f"{cfg['duration']}s",'-rate',str(rate),'-concurrency',str(row['job'].get('concurrency',32))]
    if tls:
        cmd.extend(['-ca',work()/'m8-certs/ca.pem','-proto','h2' if case=='h2' else 'h1'])
    if pid != backend:
        cmd.extend(['-origin-pid',str(backend)])
    before = stats(origin) if origin is not None else None
    with process(cmd,folder,CLIENT,scoped) as client:
        try:
            # Check the actual load process, after systemd-run and taskset exec.
            for _ in range(200):
                if Path(f'/proc/{client.pid}/exe').resolve()==binaries['load']:
                    row['client_info'] = observe(client.pid,CLIENT,scoped)
                    break
                if client.poll() is not None:
                    break
                time.sleep(.002)
            output = client.communicate(timeout=cfg['duration']+cfg['warmup']+5)[0]
            if client.returncode:
                raise RuntimeError((folder/'server.log').read_text()[-1000:])
            row['metrics'] = m = json.loads(output)
            if 'client_info' not in row:
                raise RuntimeError('could not verify client affinity')
        finally:
            if before is not None:
                after = stats(origin)
                row['upstream'] = {k:after[k]-before[k] for k in ('connections','calls','h1')}
                if row['job'].get('kind') == 'profile':
                    row['origin_lifetime'] = after
    total = m['ok']+m['errors']+m['missed']
    row['slo'] = passed(m,total) if rate else None
    if not m['ok'] or m['errors'] > total*.05 or (rate and total != rate*cfg['duration']):
        raise ValueError('unsafe or incomplete load')
    if not 0 < m['reused'] <= m['ok'] or (before is not None and row['upstream']['calls'] != row['upstream']['h1']):
        raise ValueError('connection reuse or upstream protocol')
    for role in ('server','client','origin'):
        if role in m and (m[role]['churn'] or bool(m[role]['cgroup']) != scoped):
            raise ValueError('worker replacement or incorrect scope')


def execute(folder, cfg, row, binaries, scoped, sampler, *, origin_set=ORIGIN):
    job = row['job']
    name, lang = job['product'], job['backend']
    cpus = origin_set[:job['backend_cpus']]
    with ExitStack() as stack:
        backend = stack.enter_context(process([binaries[lang]],folder,cpus,scoped))
        if not select.select([backend.stdout],[],[],3)[0]:
            raise TimeoutError('origin startup')
        addr = backend.stdout.readline().decode().strip()
        assert addr.startswith(IP+':'), addr
        origin = port = int(addr.split(':')[1])
        row['backend_info'] = observe(backend.pid,cpus,scoped)
        proc = backend
        if name == 'direct':
            row['parity'] = parity(port,origin)
        else:
            import products
            product = 'kubio' if name == 'baseline' else name
            http, https = ports(2)
            certs = work()/'m8-certs'
            cmd = products.configure(product,folder,http,https,addr,certs)
            cmd[0] = binaries[name]
            row['configs'] = {p.name:digest(p) for p in folder.iterdir() if p.is_file() and p.name!='server.log'}
            if sampler:
                sampler.raw = folder/'sample.pc'
                cmd = sampler.wrap(cmd)
            t = CLOCK()
            proc = stack.enter_context(process(cmd,folder,PROXY,scoped,name=='nginx'))
            ready(proc,http)
            row['startup_ms'] = (CLOCK()-t)*1000
            row['product_info'] = observe(proc.pid,PROXY,scoped)
            row['parity'] = parity(http,origin)
            before = stats(origin)
            row['tls'] = secure(https,certs)
            after = stats(origin)
            assert after['calls']-before['calls'] == after['h1']-before['h1'] == 2
            port = https if job['case'] in ('tls-h1','h2') else http
        if cfg['duration']:
            if sampler:
                from m8_profile import io_calls
                first = io_calls(proc.pid)
            load(folder,cfg,row,binaries,port,proc.pid,backend.pid,origin,scoped)
            if sampler:
                row['io_calls'] = {k:v-first[k] for k,v in io_calls(proc.pid).items()}
    if sampler:
        row['profile'] = sampler.read()


class Expired(BaseException):
    pass


def expire(*_):
    raise Expired('cycle deadline reached')


def cycle(cfg, out, resume):
    start = CLOCK()
    with exclusive(), tempfile.TemporaryDirectory(dir=work(),prefix='m') as tmp:
        folder = Path(tmp)
        signal.signal(signal.SIGALRM, expire)
        signal.setitimer(signal.ITIMER_REAL,cfg['time_budget']-RESERVE)
        meta, binaries = preflight(cfg,folder)
        sampler = None
        if cfg['phase']=='sample':
            from m8_profile import ProxyProfile
            sampler = ProxyProfile(folder,binaries['kubio'],Path(os.getenv('KUBIO_MAP',work()/'baseline.map')))
            meta['sampling'] = sampler.metadata
        data = restore(out,dict(schema='m8',cfg=cfg,meta=meta),resume)
        rows, jobs = data['rows'], list(matrix(cfg))
        if [r['job'] for r in rows] != jobs[:len(rows)]:
            raise ValueError('duplicate, missing or out-of-order checkpoint')
        if data.get('complete'):
            raise ValueError('already complete')
        if resume:
            from m8_report import audit
            audit(data, partial=True)
            if 'pending' in data:
                data.setdefault('interrupted',[]).append(data.pop('pending'))
        previous = data.get('elapsed_s',0)
        remaining = cfg['time_budget']-previous-RESERVE-(CLOCK()-start)
        if remaining <= (len(jobs)-len(rows))*(cfg['duration']+cfg['warmup']):
            raise ValueError('insufficient remaining budget')
        signal.setitimer(signal.ITIMER_REAL,remaining)
        data.setdefault('runs',[]).append(dict(command=sys.argv[1:], started=stamp(), reused=len(rows)))

        def save():
            data.update(elapsed_s=previous+CLOCK()-start, updated=stamp())
            checkpoint(out,data)

        try:
            for job in jobs[len(rows):]:
                row = dict(job=job, started=stamp())
                data['pending'] = row
                save()
                with tempfile.TemporaryDirectory(dir=work(),prefix='s') as trial:
                    execute(Path(trial),cfg,row,binaries,meta['scope'],sampler)
                row['finished'] = stamp()
                rows.append(data.pop('pending'))
                m = row.get('metrics',{})
                print(*job.values(), round(m.get('rps',0)), m.get('p99_ms'), m.get('missed'), flush=True)
                save()
            data['complete'] = True
        except BaseException as error:
            data['complete'] = False
            if 'pending' in data:
                data['pending']['error'] = repr(error)
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL,0)
            save()
            print('elapsed',round(data['elapsed_s'],3),flush=True)


if __name__ == '__main__':
    config, output, dry_run, restart = parse()
    if dry_run:
        for task in matrix(config):
            print(*task.values())
    else:
        cycle(config,output,restart)
