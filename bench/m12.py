"""M12 private loopback experiment. All variants in a cycle use the same score binary."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import select
import signal
import socket
import sys
import tempfile
import time
from types import SimpleNamespace

from experiment import checkpoint, digest, environment, exclusive, passed, restore, stamp
from m8 import HERE, expire, work
from m8_report import require
from m8_server import IP, parity, ports, process, ready, secure, stats
from m10 import diff, server_config
from m10_resources import Monitor
from m11 import observed, occupancy
from m11_cpu import ticks, topology, usage
from m12_plan import config, decision, plan
import products


def preflight(layout, branch):
    root = work()
    bins = dict(kubio=products.binary('kubio'), caddy=products.binary('caddy'),
                rust=root/'origin-target/release/rust-origin', driver=root/'m12load',
                score12=root/'score12', diag12=root/'diag12')
    if branch=='C':
        bins['alloc'] = root/'m12alloc.so'
    files = ['m12.py','m12_plan.py','m12_lifecycle.py','m12_runtime.rs','m12_runtime.patch',
             'm12_diag.rs','m12_diag.patch','m12load.patch','build_m12.sh','build_m12load.sh',
             'm11.py','m11_cpu.py','m11_plan.py','m10.py','m10_resources.py','m10load/main.go',
             'm8.py','m8_server.py','m8_alloc.c','m8_report.py','products.py','run.py','experiment.py',
             '../tests/tls.py','rust-origin/src/main.rs','rust-origin/Cargo.toml','rust-origin/Cargo.lock',
             '../Cargo.toml','../Cargo.lock']
    meta = environment(bins,layout['allowed'],[root/'m8-certs'/s for s in ('ca.pem','leaf.pem')])
    meta['inputs'].update({s:digest(HERE/s) for s in files})
    meta['layout'] = layout
    require(meta['executable']['score12']!=meta['executable']['diag12'],'separate builds')
    return meta,bins


def status(path):
    directory = os.open(path/'.kubio', os.O_RDONLY | os.O_DIRECTORY)
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(1)
            sock.connect(f'/proc/self/fd/{directory}/kubio.toml.sock')
            sock.sendall(b'status\n')
            with sock.makefile() as reply:
                require(reply.readline()=='OK\n','status')
                return json.load(reply)
    finally:
        os.close(directory)


def snapshots(row, group, origin, when):
    row['established_'+when] = occupancy(group,origin)
    for instance in row['instances']:
        instance[when] = status(Path(instance['path']))


def measure(folder, row, cfg, driver, group, backend, origin, layout):
    case = row['job']['case']
    rate = 12000 if case=='rate' else 0
    cmd = [driver,'-ports',','.join(map(str,row['targets'])), '-warmup','1s',
           '-duration',str(cfg['duration'])+'s','-rate',str(rate)]
    if case in ('tls','h2'):
        cmd += ['-ca',work()/'m8-certs/ca.pem']
    if case=='h2':
        cmd += ['-h2-conns','4']
    fifo = folder/'commands'
    os.mkfifo(fifo,mode=0o600)
    initial = stats(origin)
    with fifo.open('rb+',buffering=0) as signals, process(
            ['bash','-c','exec "$@" < commands','driver',*cmd],folder,layout['client'],True) as client:
        def receive(event):
            line = client.stdout.readline()
            if not line:
                raise RuntimeError((folder/'server.log').read_text(errors='replace')[-1000:])
            payload = json.loads(line)
            require(payload['event']==event,'load generator protocol')
            return payload

        row['warmup'] = receive('ready')
        row['client_info'] = observed(client.pid,layout['client'])
        require(Path(f'/proc/{client.pid}/exe').resolve()==driver,'wrong client')
        row['warmup_origin'] = diff(initial,stats(origin))
        snapshots(row,group,origin,'before')
        # For direct /api, the backend itself is the server being measured.
        roles = dict(servers=[c.proc.pid for c in group] or [backend.pid],
                     client=[client.pid],origin=[backend.pid] if group else [])
        monitor = Monitor(roles,client)
        try:
            monitor.start()
            before = stats(origin)
            first = ticks(layout['allowed'])
            monitor.begin()
            sent = time.monotonic_ns()
            signals.write(b'go\n')
            done = receive('done')
            received = time.monotonic_ns()
            monitor.end()
            last = ticks(layout['allowed'])
            row['window_ns'] = dict(elapsed=done['elapsed_ns'],external=received-sent,
                                    sent=sent,received=received)
            row['host'] = dict(first=first,last=last,busy_pct=usage(first,last))
            row['metrics'] = m = receive('result')
            row['resources'] = resources = monitor.finish()
        finally:
            monitor.close()
        row['upstream'] = diff(before,stats(origin))
        snapshots(row,group,origin,'after')
        signals.write(b'stop\n')
        require(client.wait(timeout=2)==0,'client exit')
    cpu = sum(s['user_s']+s['system_s'] for s in resources['servers'])
    row['cpu_us_per_ok'] = cpu*1e6/m['ok']
    row['cores'] = cpu/m['seconds']
    row['slo'] = passed(m,rate*cfg['duration']) if rate else None


def sample(folder, row, cfg, bins, backend, origin, endpoints, layout):
    cpus = layout['product']
    j = row['job']
    v = j['variant']
    row.update(instances=[], processes=[])
    if v=='direct':
        row.update(binary='rust',targets=[origin]*2)
        measure(folder,row,cfg,bins['driver'],[],backend,origin,layout)
        return
    diag = j['group']=='diag'
    alloc = diag and cfg['branch']=='C'
    row['binary'] = 'diag12' if diag else 'score12'
    binary = bins[row['binary']]
    certs = work()/'m8-certs'
    group = []
    n = 1 if v=='A' else 2
    count = 2 if v=='C' else 1
    for i in range(n):
        path = folder/f's{i}'
        path.mkdir()
        http,tls = endpoints[2*i:2*i+2]
        products.configure('kubio',path,http,tls,f'{IP}:{origin}',certs)
        conf = path/'kubio.toml'
        text = server_config(conf.read_text(),'A' if n==1 else 'B')
        conf.write_text(text)
        row['instances'].append(dict(path=str(path),http=http,tls=tls,config=text,sha256=digest(conf)))
    with ExitStack() as stack:
        for i in range(count):
            cwd = folder/f'p{i}'
            cwd.mkdir()
            sets = row['instances'][i::count]
            args = [binary,v,*[Path(s['path'])/'kubio.toml' for s in sets]]
            if alloc:
                args = ['env',f"LD_PRELOAD={bins['alloc']}",*args]
            cmd = ['prlimit',f'--nofile={4096//count}:{4096//count}','--',*args]
            proc = stack.enter_context(process(cmd,cwd,cpus,True))
            for s in sets:
                ready(proc,s['http'])
            require(Path(f'/proc/{proc.pid}/exe').resolve()==binary,'wrong server')
            rec = dict(pid=proc.pid,info=observed(proc.pid,cpus),
                       identity=json.loads((cwd/'identity.json').read_text()))
            row['processes'].append(rec)
            group.append(SimpleNamespace(proc=proc,cwd=cwd,rec=rec))
        for s in row['instances']:
            s['parity'] = parity(s['http'],origin)
            s['secure'] = secure(s['tls'],certs)
        key = 'tls' if j['case'] in ('tls','h2') else 'http'
        row['targets'] = [s[key] for s in row['instances']] * (2//n)
        if j['reverse']:
            row['targets'].reverse()
        measure(folder,row,cfg,bins['driver'],group,backend,origin,layout)
        for c in group:
            c.proc.terminate()
        for c in group:
            c.rec['exit_code'] = c.proc.wait(timeout=1)
            require(c.rec['exit_code']==0,'server shutdown')
            c.rec['final'] = json.loads((c.cwd/'identity-final.json').read_text())
            if diag:
                c.rec['diag'] = json.loads((c.cwd/'diag.json').read_text())
            else:
                require(not (c.cwd/'diag.json').exists(),'diagnostics on score')
            if alloc:
                c.rec['alloc'] = json.loads((c.cwd/'usage.json').read_text())
    require(not any(folder.glob('s*/.kubio/*.sock')),'management socket left behind')


def run(cfg, out, layout, start, source):
    from m12_audit import audit_row
    phase = cfg['phase']
    data = restore(out,dict(schema='m12',cfg=cfg,complete=False,command=sys.argv[1:]),False)

    def save():
        data.update(elapsed_s=time.monotonic()-start,updated=stamp())
        checkpoint(out,data)

    with exclusive():
        previous = signal.signal(signal.SIGALRM,expire)
        signal.setitimer(signal.ITIMER_REAL,max(.01,cfg['budget_s']-4-(time.monotonic()-start)))
        try:
            with tempfile.TemporaryDirectory(dir=work(),prefix='m') as tmp:
                root = Path(tmp)
                data['meta'],bins = preflight(layout,cfg['branch'])
                if source:
                    data['previous'] = digest(source)
                    prior = json.loads(source.read_text())['meta']
                    for k in ('production_sha256','layout','inputs','git'):
                        require(prior[k]==data['meta'][k], 'changed '+k)
                    for k,x in prior['executable'].items():
                        require(x==data['meta']['executable'][k],'changed '+k)
                if phase=='smoke':
                    from m12_lifecycle import check
                    data['lifecycle'] = check(root,bins['score12'],layout['product'],work()/'m8-certs')
                with process([bins['rust']],root,layout['origin'],True) as backend:
                    if not select.select([backend.stdout],[],[],3)[0]:
                        raise TimeoutError('Rust origin')
                    addr = backend.stdout.readline().decode().strip()
                    require(addr.startswith(IP+':'),'wrong origin')
                    data['origin'] = dict(addr=addr,pid=backend.pid,info=observed(backend.pid,layout['origin']))
                    endpoints = ports(4)
                    for i,j in enumerate(plan(phase,cfg['branch']),1):
                        row = data['pending'] = dict(job=j,started=stamp())
                        save()
                        with tempfile.TemporaryDirectory(dir=root,prefix='r') as trial:
                            sample(Path(trial),row,cfg,bins,backend,int(addr.split(':')[1]),endpoints,layout)
                        row['finished'] = stamp()
                        audit_row(row,data)
                        data['rows'].append(data.pop('pending'))
                        m = row['metrics']
                        print(i,*j.values(),round(m['rps']),round(row['cpu_us_per_ok'],3),
                              m['p99_ms'],m['errors'],m['missed'],flush=True)
                require(backend.returncode in (0,-signal.SIGTERM),'origin exit')
            data['complete'] = True
            if phase=='primary':
                print(decision(data['rows']))
        except BaseException as exc:
            data['error'] = repr(exc)
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL,0)
            signal.signal(signal.SIGALRM,previous)
            save()
            print('elapsed',round(data['elapsed_s'],3),flush=True)


if __name__=='__main__':
    start = time.monotonic()
    p = argparse.ArgumentParser(description=__doc__,allow_abbrev=False)
    p.add_argument('--phase',choices=['smoke','primary','follow'],required=True)
    p.add_argument('--previous',type=Path)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--dry-run',action='store_true')
    args = p.parse_args()
    branch = None
    if args.phase!='smoke':
        from m12_audit import audit
        if not args.previous:
            p.error('supply previous successful phase')
        previous = json.loads(args.previous.read_text())
        audit(previous)
        require(previous['cfg']['phase']==('primary' if args.phase=='follow' else 'smoke'),'wrong phase')
        if args.phase=='follow':
            branch = decision(previous['rows'])['branch']
    cfg = config(args.phase,branch)
    placement = topology()
    print(cfg,{k:placement[k] for k in ('product','origin','client')},flush=True)
    if cfg['estimate_s']>cfg['budget_s'] or args.output.exists():
        p.error('check budget and choose an unused output')
    if args.dry_run:
        for j in plan(args.phase,branch):
            print(j)
    else:
        run(cfg,args.output,placement,start,args.previous)
