"""M17 local trials. Require an immutable dry run and fresh, linked outputs."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time

from experiment import checkpoint, digest, environment, exclusive, passed, restore, stamp
from m8 import HERE, expire, work
from m8_report import require
from m8_server import ports, process, stats
from m10_resources import Monitor
from m11 import observed
from m11_cpu import ticks, topology, usage
from m12 import snapshots
from m13 import throttling
from m13_server import statuses
from m14 import origin_for
from m15 import sources
from m13_server import configure
import m15_profile
from contextlib import contextmanager
from types import SimpleNamespace
import m16
import m17_drain
import m17_wire
from m17_plan import PRIMARY, plan, RULES
import products

LIMIT = {'diag-a':30, 'diag-b':30, 'smoke':30, 'primary':150, 'follow':90, 'isolate':90}
PREV = {'diag-a':None, 'diag-b':'diag-a', 'smoke':'diag-b', 'primary':'smoke',
        'follow':'primary', 'isolate':'primary'}


def config(phase,case=None):
    limit = LIMIT[phase]
    def pair(v,g):
        return [dict(variant=v,group=g,case=c,block=0,reverse=False) for c in PRIMARY]
    if phase=='smoke':
        return dict(phase=phase,budget_s=30,jobs=[],estimate_s=29,tests=m16.TEST_CMDS,
                    wire_s=4,equivalence_s=2,gate_s=2,protocols_s=2,regression_s=16,cleanup_s=3)
    duration = 2 if phase=='follow' else 3
    if phase.startswith('diag'):
        arm = phase[-1].upper()
        jobs = pair(arm,'clock')+pair(arm,'alloc')
        checks,reserve = 5,4
    else:
        jobs = (pair('direct','calibration') if phase=='primary' else []) + plan(phase,case)
        checks,reserve = (10 if phase=='isolate' else 0),12
    estimate = (duration+2)*len(jobs)+checks+reserve
    require(estimate<=limit,'budget')
    return dict(phase=phase,budget_s=limit,estimate_s=estimate,jobs=jobs,duration=duration,warmup=1,
                setup_cleanup_s=len(jobs),checks_s=checks,reserve_s=reserve,isolated_case=case)


def inputs(phase,layout):
    root = work()
    arms = 'A' if phase=='diag-a' else 'ABC' if phase=='isolate' else 'AB'
    bins = dict(rust=root/'origin-target/release/rust-origin',driver=root/'m17load',
                caddy=products.binary('caddy'),alloc=root/'counters.so')
    for arm in arms:
        bins[arm] = root/(arm+'17')
        if arm!='C':
            bins[arm+'clock'] = root/(arm+'clock')
    meta = environment(bins,layout['allowed'],[root/'m8-certs'/p for p in ('ca.pem','leaf.pem')])
    files = ['m17.py','m17_plan.py','m17_drain.py','m17_probe.py','m17_probe.rs','m17_wire.py',
             'build_m17.sh','build_m17tools.sh','m17load.patch','m17origin.patch','m17load_test.go',
             'm16.py','m16_plan.py','m16_drain.py','m16_gate.py','m16_probe.py','m16_equivalence.py',
             'm15.py','m15_plan.py','m15_report.py','m15_equivalence.py','m15_profile.py','m15_alloc.patch',
             'm14.py','m14_gate.py','m14_audit.py','m13.py','m13_audit.py','m13_server.py','m12.py',
             'm12_audit.py','m12_lifecycle.py','m11.py','m11_cpu.py','m10.py','m10_resources.py',
             'm10_report.py','m8.py','m8_alloc.c','m8_report.py','m8_server.py','experiment.py',
             'products.py','run.py','m10load/main.go','m12load.patch','m13load.patch','m13_dist.patch',
             'rust-origin/Cargo.toml','rust-origin/Cargo.lock','rust-origin/src/main.rs',
             *['../'+cmd[2] for cmd in m16.TEST_CMDS]]
    if phase not in ('diag-a','diag-b'):
        files.append('m17_report.py')
    meta['inputs'].update({f:digest(HERE/f) for f in files})
    meta['inputs'].update({k:digest(root/k) for k in (
        'hyper-1.13.1/src/proto/h1/io.rs','hyper-1.13.1/src/m17.rs',
        'hyper-util-0.1.22/src/client/legacy/client.rs','hyper-util-0.1.22/src/client/legacy/pool.rs')})
    meta.update(layout=layout,sources={k:sources(root/k) for a in arms
                for k in ([a] if a=='C' else [a,'probe'+a])})
    require(meta['sources']['A']==sources(HERE.parent),'changed M16 baseline')
    require(len({d['sha256'] for d in meta['executable'].values()})==len(bins),'duplicate binary')
    return meta,bins


def delta(a,b):
    change = {k:b[k]-a[k] for k in ('calls','h1','closed','unused')}
    change.update(first=b['connections']-a['connections'],connections=b['accepted']-a['accepted'])
    return change


def observe_origin(row,port,key):
    point = row.setdefault('origin_events',{})[key] = dict(begin_ns=time.monotonic_ns())
    point['stats'] = stats(port)
    point['end_ns'] = time.monotonic_ns()
    return point['stats']


def measure(folder,row,cfg,driver,group,backend,origin,layout):
    case = row['job']['case']
    rate = 12000 if case=='rate' else 0
    cmd = [driver,'-ports',','.join(map(str,row['targets'])),'-warmup','1s',
           '-duration',str(cfg['duration'])+'s','-rate',str(rate),
           '-concurrency','128' if case=='wide' else '32']
    if case.startswith('h2'):
        cmd += ['-ca',work()/'m8-certs/ca.pem','-h2-conns',case[-1]]
    if case=='closed' and cfg['phase']!='follow':
        cmd.append('-medium')
    row['driver_command'] = list(map(str,cmd))
    fifo = folder/'commands'
    os.mkfifo(fifo,mode=0o600)
    initial = observe_origin(row,origin,'initial')
    with fifo.open('rb+',buffering=0) as signals, process(
            ['bash','-c','exec "$@" < commands','driver',*cmd],folder,layout['client'],True) as client:
        def receive(event):
            line = client.stdout.readline()
            if not line:
                raise RuntimeError((folder/'server.log').read_text(errors='replace')[-1000:])
            payload = json.loads(line)
            require(payload['event']==event,'generator protocol')
            return payload

        row['warmup'] = receive('ready')
        row['client_info'] = observed(client.pid,layout['client'])
        require(Path(f'/proc/{client.pid}/exe').resolve()==driver,'wrong client')
        row['warmup_origin'] = delta(initial,observe_origin(row,origin,'warm'))
        snapshots(row,group,origin,'before')
        roles = dict(servers=[c.proc.pid for c in group] or [backend.pid],client=[client.pid],origin=[backend.pid] if group else [])
        monitor = Monitor(roles,client)
        try:
            monitor.start()
            before = observe_origin(row,origin,'before')
            first = ticks(layout['allowed'])
            row['throttle_before'] = throttling(group)
            monitor.begin()
            sent = time.monotonic_ns()
            signals.write(b'go\n')
            # One control query per set at halfway. Include its cost in every arm.
            time.sleep(cfg['duration']/2)
            row['during'] = statuses(row['instances'])
            mid = time.monotonic_ns()
            done = receive('done')
            received = time.monotonic_ns()
            monitor.end()
            row['throttle_after'] = throttling(group)
            last = ticks(layout['allowed'])
            row['window_ns'] = dict(elapsed=done['elapsed_ns'],external=received-sent,
                                    sent=sent,mid=mid,received=received)
            row['host'] = dict(first=first,last=last,busy_pct=usage(first,last))
            row['metrics'] = m = receive('result')
            row['resources'] = resources = monitor.finish()
        finally:
            monitor.close()
        row['upstream'] = delta(before,observe_origin(row,origin,'after'))
        snapshots(row,group,origin,'after')
        signals.write(b'stop\n')
        require(client.wait(timeout=2)==0,'client exit')
    cpu = sum(s['user_s']+s['system_s'] for s in resources['servers'])
    row['cpu_us_per_ok'] = cpu*1e6/m['ok']
    row['cores'] = cpu/m['seconds']
    row['slo'] = passed(m,rate*cfg['duration']) if rate else None


@contextmanager
def server(folder,row,bins,layout,origin,endpoints):
    j = row['job']
    arm,mode = j['variant'],j['group']
    key = row['binary'] = arm+'clock' if mode=='clock' else arm
    sets = row['instances'] = configure(folder,'A',endpoints,origin)
    path = Path(sets[0]['path'])
    if j['case']=='closed' and j['group']!='follow':
        # The new D resource is an exact exception like /api, only in this test fixture.
        f = path/'kubio.toml'
        text = f.read_text().replace('"/api/big",','"/api/big", "/api/medium",')
        require('"/api/medium"' in text,'missing D endpoint')
        f.write_text(text)
        sets[0].update(config=text,sha256=digest(f))
    control = path/'.kubio/kubio.toml.sock'
    prefix = ['prlimit','--nofile=4096:4096','--']
    if mode in ('alloc','pc'):
        prefix += ['env','LD_PRELOAD='+str(bins[mode])]
    cmd = [*prefix,bins[key],'run','-c',path/'kubio.toml']
    cpus = layout['product']
    with process(cmd,folder,cpus,True) as proc:
        deadline = time.monotonic()+1.5
        while not control.is_socket():
            if proc.poll() is not None or time.monotonic()>deadline:
                raise RuntimeError((folder/'server.log').read_text()[-500:])
            time.sleep(.002)
        base = Path('/proc')/str(proc.pid)
        require((base/'exe').resolve()==bins[key],'wrong product binary')
        rec = dict(pid=proc.pid, info=observed(proc.pid,cpus),
                   command=list(map(str,cmd)),sha256=digest(base/'exe'),
                   preload=[x.decode() for x in (base/'environ').read_bytes().split(b'\0')
                            if x.startswith(b'LD_PRELOAD=')])
        row['processes'] = [rec]
        row['initial'] = statuses(sets)
        port = sets[0]['tls' if j['case'].startswith('h2') else 'http']
        row['targets'] = [port,port]
        row['prewarm'] = statuses(sets)
        yield [SimpleNamespace(proc=proc)]
    rec.update(exit_code=proc.returncode,control_removed=not control.exists())
    require(proc.returncode==0 and rec['control_removed'],'product shutdown')
    if mode in ('pc','alloc','clock'):
        row['profile'] = m15_profile.read(folder,mode)


def sample(folder,row,cfg,bins,layout,endpoints):
    with origin_for(folder,row,bins,layout) as (backend,origin):
        if row['job']['variant']=='direct':
            row.update(binary='rust',instances=[],processes=[],targets=[origin]*2)
            measure(folder,row,cfg,bins['driver'],[],backend,origin,layout)
        else:
            with server(folder,row,bins,layout,origin,endpoints) as group:
                measure(folder,row,cfg,bins['driver'],group,backend,origin,layout)
            if row['job']['group']=='clock':
                before,after = (row['instances'][0][k] for k in ('before','after'))
                row['profile'] = {k[4:]:after[k]-v for k,v in before.items() if k.startswith('m17_')}


def links(out,phase):
    prev = PREV[phase]
    names = [prev+'.json'] if prev else []
    case = None
    if prev:
        prior = json.loads(out.with_name(names[0]).read_text())
        require(prior['complete'] and prior['cfg']['phase']==prev,'predecessor')
        names.extend(['candidate.patch','design.json'])
        if phase not in ('diag-b','smoke'):
            from m17_report import replay
            summary = replay(out.with_name(prev+'.json'))
            require(phase in summary['next'],'wrong branch')
        if phase=='isolate':
            names.extend(['isolate-design.json','reduced.patch'])
            case = json.loads(out.with_name('isolate-design.json').read_text())['case']
    return {k:digest(out.with_name(k)) for k in names},case


def run(start,args):
    phase,out = args.phase,args.output
    require(out.name==phase+'.json' and not out.exists(),'use fresh output')
    previous,case = links(out,phase)
    cfg,layout = config(phase,case),topology()
    incomplete = out.with_name('diag-a-interrupted.json')
    recovering = phase=='diag-a' and incomplete.exists()
    if recovering:
        old = json.loads(incomplete.read_text())
        require(not old['complete'] and old['pending']['job']==cfg['jobs'][1]
                and [r['job'] for r in old['rows']]==cfg['jobs'][:1]
                and old['drain_s']<4 and old['elapsed_s']<7, 'unexpected recovery input')
        previous[incomplete.name] = digest(incomplete)
        cfg.update(estimate_s=19,budget_s=23,prior_charged_s=7,remaining_windows=3,checks_s=0,setup_cleanup_s=3)
    meta,bins = inputs(phase,layout)
    if recovering:
        for k in ('executable','sources','layout'):
            require(old['meta'][k]==meta[k],'recovery changed '+k)
    record = out.with_name(phase+'-plan.json')
    dry = dict(cfg=cfg,layout=layout,previous=previous,rules=RULES,executables=meta['executable'],
               inputs=meta['inputs'],sources=meta['sources'],headroom='direct > proxy peak, no throttling, '
               'proxy samples origin <95% x 2 and generator <95% x 4 logical CPUs')
    if phase.startswith('diag') and not recovering:
        arm = phase[-1].upper()
        dry['drain'] = m17_drain.plan(bins[arm],bins[arm])
        dry['drain'].update(binaries={arm:digest(bins[arm])},total_s=5,rounds_s=2,cleanup_s=1,warmup_s=.5,waits_s=.5)
    print(phase,'estimate',cfg['estimate_s'],'limit',cfg['budget_s'],'windows',len(cfg['jobs']),flush=True)
    if args.dry_run:
        with record.open('x') as f:
            print(json.dumps(dry,indent=2),file=f)
        return
    require(json.loads(record.read_text())==dry,'missing or stale dry run')
    data = restore(out,dict(schema='m17',cfg=cfg,meta=meta,complete=False,command=sys.argv[1:],
                            dry_run=digest(record),previous=previous),False)

    def save():
        data.update(elapsed_s=time.monotonic()-start,updated=stamp())
        checkpoint(out,data)

    with exclusive():
        prior_alarm = signal.signal(signal.SIGALRM,expire)
        signal.setitimer(signal.ITIMER_REAL,max(.01,cfg['budget_s']-2.5-(time.monotonic()-start)))
        try:
            with tempfile.TemporaryDirectory(dir=work(),prefix='m') as tmp:
                root = Path(tmp)
                if recovering:
                    data.update({k:old[k] for k in ['drain','drain_s','rows']})
                elif phase.startswith('diag'):
                    data['drain'] = {}
                    begin = time.monotonic()
                    asyncio.run(asyncio.wait_for(m17_drain.trial(root/'drain',bins[arm],ports(1)[0],data['drain']),4))
                    data['drain_s'] = time.monotonic()-begin
                    save()
                if phase in ('smoke','isolate'):
                    target = 'B' if phase=='smoke' else 'C'
                    data['wire'] = m17_wire.check(root,bins['A'],bins[target])
                    save()
                    m17_wire.validate(data['wire'])
                    if phase=='smoke':
                        m16.smoke(root,data,bins,layout,save)
                    else:
                        m16.paired(root,data,bins,target,save)
                endpoints = ports(2)
                for i,j in enumerate(cfg['jobs'][len(data['rows']):],len(data['rows'])+1):
                    row = data['pending'] = dict(job=j,started=stamp())
                    save()
                    with tempfile.TemporaryDirectory(dir=root,prefix='r') as trial:
                        sample(Path(trial),row,cfg,bins,layout,endpoints)
                    row['finished'] = stamp()
                    data['rows'].append(data.pop('pending'))
                    m = row['metrics']
                    print(i,j['variant'],j['case'],round(m['rps']),round(row['cpu_us_per_ok'],3),
                          m['p99_ms'],m['errors'],m['missed'],row['upstream'],flush=True)
            data['complete'] = True
        except BaseException as exc:
            data.update(complete=False,error=repr(exc))
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL,0)
            signal.signal(signal.SIGALRM,prior_alarm)
            save()
            print('elapsed',round(data['elapsed_s'],3),flush=True)


if __name__=='__main__':
    start = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__,allow_abbrev=False)
    parser.add_argument('--phase',choices=PREV,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument("--dry-run",action="store_true")
    run(start,parser.parse_args())
