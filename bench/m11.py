"""CPU masks on identified Tokio workers only. All services run in private child scopes."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import select
import signal
import sys
import tempfile
import time

from experiment import checkpoint, digest, environment, exclusive, passed, restore, stamp
from m8 import HERE, expire, work
from m8_report import require
from m8_server import IP, observe, parity, ports, process, ready, secure, stats, openssl
from m10 import diff, server_config
from m10_resources import Monitor
from m11_affinity import Controller
from m11_cpu import limits, ticks, topology, usage
from m11_plan import config, masks, plan, strongest
import products


def preflight(layout):
    root = work()
    certs = root/'m8-certs'
    if not certs.exists():
        certs.mkdir(mode=0o700)
        openssl(certs)
    bins = dict(kubio=products.binary('kubio'), caddy=products.binary('caddy'),
                rust=root/'origin-target/release/rust-origin', driver=root/'m10load',
                score11=root/'score11', diag11=root/'diag11')
    inputs = ['m11.py','m11_affinity.py','m11_plan.py','m11_cpu.py','m11_report.py',
              'm11_identity.patch','m11_identity.rs','build_m11.sh','m10_workers.patch',
              'm10.py','m10_resources.py','m10_report.py','m10load/main.go','m8.py','m8_server.py',
              'm8_report.py','products.py','run.py','experiment.py','../tests/tls.py',
              'rust-origin/src/main.rs','rust-origin/Cargo.toml','rust-origin/Cargo.lock',
              '../Cargo.toml','../Cargo.lock']
    meta = environment(bins,layout['allowed'],[certs/'ca.pem',certs/'leaf.pem'])
    meta['inputs'].update({s:digest(HERE/s) for s in inputs})
    meta['layout'] = layout
    require(meta['executable']['score11'] != meta['executable']['diag11'], 'builds must be separate')
    return meta,bins


def occupancy(controllers, origin):
    """Count established connections, not checkouts. Outside the CPU window."""
    table = {}
    for line in Path('/proc/self/net/tcp').read_text().splitlines()[1:]:
        f = line.split()
        if f[3]=='01' and f[2]==f'0100007F:{origin:04X}':
            table[f'socket:[{f[9]}]'] = int(f[1].split(':')[1],16)
    out = []
    for ctrl in controllers:
        sockets = []
        for fd in (Path('/proc')/str(ctrl.proc.pid)/'fd').iterdir():
            try:
                inode = os.readlink(fd)
            except FileNotFoundError:
                continue
            if inode in table:
                sockets.append(table[inode])
        out.append(sorted(sockets))
    return out


def observed(pid, cpus):
    return dict(**observe(pid,cpus,True), limits=limits(pid))


def measure(folder, row, cfg, driver, controllers, backend, origin, layout):
    j = row['job']
    rate = 12000 if j['case']=='rate' else 0
    cmd = [driver,'-ports',','.join(map(str,row['targets'])), '-warmup','1s',
           '-duration',str(cfg['duration'])+'s','-rate',str(rate)]
    fifo = folder/'commands'
    os.mkfifo(fifo,mode=0o600)
    initial = stats(origin)
    with fifo.open('rb+',buffering=0) as signals, process(
            ['bash','-c','exec "$@" < commands','driver',*cmd], folder,layout['client'],True) as client:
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
        for ctrl in controllers:
            ctrl.check('ready')
        row['established_before'] = occupancy(controllers,origin)
        roles = dict(servers=[c.proc.pid for c in controllers],client=[client.pid],origin=[backend.pid])
        monitor = Monitor(roles,client)
        try:
            monitor.start()
            before = stats(origin)
            first = ticks(layout['allowed'])
            monitor.begin()
            sent = time.monotonic_ns()
            signals.write(b'go\n')
            # No CPU inference from last processor fields. Poll identity and affinity
            # independently of the per-TID Linux scheduling counters at go/done.
            while not select.select([client.stdout],[],[],.20)[0]:
                for ctrl in controllers:
                    ctrl.check('during')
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
        row['established_after'] = occupancy(controllers,origin)
        signals.write(b'stop\n')
        require(client.wait(timeout=2)==0, 'client exit')
    row['cpu_us_per_ok'] = sum(s['cpu_s'] for s in resources['servers'])*1e6/m['ok']
    row['slo'] = passed(m,rate*cfg['duration']) if rate else None


def sample(folder, row, cfg, bins, backend, origin, endpoints, layout):
    cpus = layout['product']
    j = row['job']
    assignments = masks(j,cpus)
    row['binary'] = 'diag11' if j['workers'] else 'score11'
    binary = bins[row['binary']]
    certs = work()/'m8-certs'
    controllers = []
    row['instances'] = []
    with ExitStack() as stack:
        for i,target in enumerate(assignments):
            path = folder/str(i)
            path.mkdir()
            http,tls = endpoints[2*i:2*i+2]
            cmd = products.configure('kubio',path,http,tls,f'{IP}:{origin}',certs)
            cmd = ['env',f'KUBIO_M11_WORKERS={len(target)}',binary,*cmd[1:]]
            conf = path/'kubio.toml'
            # M10 B halves the budgets. M11 C and D use those same halves.
            text = server_config(conf.read_text(),'B' if len(assignments)==2 else 'A')
            conf.write_text(text)
            item = dict(http=http,tls=tls,config=text,sha256=digest(conf))
            row['instances'].append(item)
            proc = stack.enter_context(process(cmd,path,cpus,True))
            ready(proc,http)
            item['process'] = observed(proc.pid,cpus)
            item['parity'] = parity(http,origin)
            item['secure'] = secure(tls,certs)
            ctrl = Controller(proc,path,binary,cpus,target)
            item['affinity'] = ctrl.record
            ctrl.prepare()
            controllers.append(ctrl)
        row['targets'] = [s['http'] for s in row['instances']] * (2//len(assignments))
        measure(folder,row,cfg,bins['driver'],controllers,backend,origin,layout)
        for ctrl in controllers:
            ctrl.check('end')
    for ctrl,item in zip(controllers,row['instances'],strict=True):
        item['affinity'] = ctrl.finish()
        if j['workers']:
            item['runtime'] = json.loads((ctrl.path/'workers.json').read_text())


def failure_probe(root,binary,cpus):
    """L1: force a missing config, check child reaping and work directory cleanup."""
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        path = Path(tmp)
        with process(['env','KUBIO_M11_WORKERS=2',binary,'run','-c','missing.toml'],path,cpus,True) as child:
            status = child.wait(timeout=3)
            require(status!=0 and (path/'identity.json').is_file(), 'invalid failed-start probe')
            pid = child.pid
    require(not path.exists() and not Path(f'/proc/{pid}').exists(),'failed-start cleanup')
    return dict(pid=pid,exit_code=status,reaped=True,directory_removed=True)


def run(cfg, out, layout):
    from m11_report import audit_row
    start = time.monotonic()
    phase = cfg['phase']
    data = restore(out,dict(schema='m11',cfg=cfg,complete=False,command=sys.argv[1:]),False)

    def save():
        data.update(elapsed_s=time.monotonic()-start,updated=stamp())
        checkpoint(out,data)

    with exclusive():
        previous = signal.signal(signal.SIGALRM,expire)
        signal.setitimer(signal.ITIMER_REAL,cfg['budget_s']-4-(time.monotonic()-start))
        try:
            with tempfile.TemporaryDirectory(dir=work(),prefix='m') as tmp:
                root = Path(tmp)
                data['meta'],bins = preflight(layout)
                if phase=='smoke':
                    data['failure_probe'] = failure_probe(root,bins['score11'],layout['product'])
                with process([bins['rust']],root,layout['origin'],True) as backend:
                    if not select.select([backend.stdout],[],[],3)[0]:
                        raise TimeoutError('Rust origin')
                    addr = backend.stdout.readline().decode().strip()
                    require(addr.startswith(IP+':'),'wrong origin')
                    data['origin'] = dict(addr=addr,pid=backend.pid,info=observed(backend.pid,layout['origin']))
                    endpoints = ports(4)
                    jobs = plan(phase)
                    if phase=='primary':
                        data['pairs'] = 4
                    i = 0
                    while i<len(jobs):
                        if phase=='structure' and i==16:
                            data['contrast'] = strongest(data['rows'])
                            jobs = plan(phase,data['contrast'])
                        if phase=='primary' and i in (4,8,12,16):
                            # Never drop just the slow arm or just one load point.
                            left = cfg['budget_s']-(time.monotonic()-start)
                            if left < 8*(cfg['duration']+2)+8:
                                data['pairs'] = i//4-1
                                jobs = plan(phase,pairs=data['pairs'])
                        row = data['pending'] = dict(job=jobs[i],started=stamp())
                        save()
                        with tempfile.TemporaryDirectory(dir=root,prefix='r') as trial:
                            sample(Path(trial),row,cfg,bins,backend,int(addr.split(':')[1]),endpoints,layout)
                        row['finished'] = stamp()
                        audit_row(row,data)
                        data['rows'].append(data.pop('pending'))
                        i += 1
                        m = row['metrics']
                        print(i,*row['job'].values(),round(m['rps']),round(row['cpu_us_per_ok'],3),
                              m['p99_ms'],m['errors'],m['missed'],flush=True)
                require(backend.returncode in (0,-signal.SIGTERM),'origin exit')
            data['complete'] = True
        except BaseException as exc:
            data['error'] = repr(exc)
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL,0)
            signal.signal(signal.SIGALRM,previous)
            save()
            print('elapsed',round(data['elapsed_s'],3),flush=True)


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__,allow_abbrev=False)
    p.add_argument('--phase',choices=['smoke','primary','structure'],required=True)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--dry-run',action='store_true')
    args = p.parse_args()
    cfg = config(args.phase)
    placement = topology()
    print(cfg,{k:placement[k] for k in ('product','origin','client')},flush=True)
    if cfg['estimate_s'] > cfg['budget_s'] or args.output.exists():
        p.error('check budget and choose an unused output')
    if args.dry_run:
        for j in plan(args.phase):
            print(j,masks(j,placement['product']))
        if args.phase=='structure':
            print('Also 4 rate windows, strongest median of B/A, D/C, C/A, D/B then reverse order')
    else:
        run(cfg,args.output,placement)
