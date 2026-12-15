"""M13 Linux single-port trial. Require a saved dry run and verified predecessor."""
import argparse
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time

from experiment import checkpoint, digest, environment, exclusive, passed, restore, stamp
from m8 import HERE, expire, work
from m8_report import require
from m8_server import IP, parity, ports, process, secure, stats
from m10 import diff
from m10_resources import Monitor, _scope
from m11 import observed
from m11_cpu import ticks, topology, usage
from m12 import snapshots
from m13_plan import RULES, plan, selection, follow, _values, _contrast, _json
from m13_server import serving, statuses
import products

VARIANTS = ('A','R2','R1','C1')
TESTS = [['unit.test'],['m13load.test','-test.v'],
         ['python3','-B','-m','unittest','discover','-s','bench','-p','test_m1[23]*.py'],
         ['python3','-B','tests/proxy.py'],['python3','-B','tests/proxy_grpc.py']]


def schedule(phase,branch):
    def diag(v,case):
        return dict(variant=v,case=case,group='diag',block=0,reverse=False)

    if phase=='smoke':
        return [diag(v,'closed') for v in VARIANTS]
    jobs = plan(phase,branch)
    if phase=='primary':
        # Full-duration ownership observations precede the unchanged 20 scores.
        jobs = [diag(v,'closed') for v in VARIANTS[1:]] + jobs
    if phase=='follow' and branch in ('R1','C1'):
        jobs.extend(diag(v,c) for c in ('h2x1','h2x4') for v in ('A',branch))
    return jobs


def config(phase,branch=None):
    require((phase=='follow')==bool(branch),'no authorized branch')
    jobs = schedule(phase,branch)
    duration = {'smoke':1,'primary':4,'follow':5}[phase]
    warmup = 1
    overhead = len(jobs)
    functional = 12 if phase=='smoke' else 0
    reserve = 5 if phase=='smoke' else 20
    estimate = len(jobs)*(duration+warmup)+overhead+functional+reserve
    budget = 30 if phase=='smoke' else 180
    require(estimate<=budget,'exceeds cycle budget')
    return dict(phase=phase,branch=branch,duration=duration,warmup=warmup,jobs=jobs,
                budget_s=budget,setup_cleanup_s=overhead,functional_s=functional,
                reserve_s=reserve,estimate_s=estimate,regression=TESTS if phase=='smoke' else [])


def preflight(layout):
    root = work()
    bins = dict(kubio=products.binary('kubio'),caddy=products.binary('caddy'),
                rust=root/'origin-target/release/rust-origin',driver=root/'m13load',
                score13=root/'score13',diag13=root/'diag13')
    files = ['m13.py','m13_audit.py','m13_server.py','m13_lifecycle.py','m13_plan.py',
             'm13_runtime.patch','m13_diag.patch','m13load.patch','build_m13.sh','build_m13load.sh',
             'm12.py','m12_audit.py','m12_lifecycle.py','m12_runtime.rs','m12_runtime.patch',
             'm12_diag.rs','m12_diag.patch','m12load.patch','m10load/main_test.go',
             'm11.py','m11_cpu.py','m10.py','m10_report.py','m10_resources.py','m10load/main.go',
             'm8.py','m8_server.py','m8_report.py','products.py','run.py','experiment.py',
             '../tests/tls.py','rust-origin/src/main.rs','rust-origin/Cargo.toml','rust-origin/Cargo.lock',
             '../Cargo.toml','../Cargo.lock']
    meta = environment(bins,layout['allowed'],[root/'m8-certs'/s for s in ('ca.pem','leaf.pem')])
    meta['inputs'].update({s:digest(HERE/s) for s in files})
    meta.update(layout=layout,euid=os.geteuid())
    require(meta['executable']['score13']!=meta['executable']['diag13'],'separate builds')
    return meta,bins


def run_regressions(data):
    for case in TESTS:
        cmd = list(case)
        if cmd[0]!='python3':
            cmd[0] = str(work()/cmd[0])
        start = time.monotonic()
        proc = subprocess.run(cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
        text = proc.stdout.replace(str(work()),'$KUBIO_WORK')
        data.setdefault('tests',[]).append(dict(command=case,elapsed_s=time.monotonic()-start,
                                                code=proc.returncode,output=text))
        require(proc.returncode==0,text[-1000:])


def throttling(group):
    out = []
    for c in group:
        fields = dict(s.split() for s in (_scope(c.proc.pid)/'cpu.stat').read_text().splitlines())
        out.append({k:int(fields[k]) for k in ('nr_throttled','throttled_usec') if k in fields})
    return out


def measure(folder,row,cfg,driver,group,backend,origin,layout):
    case = row['job']['case']
    rate = 12000 if case=='rate' else 0
    cmd = [driver,'-ports',','.join(map(str,row['targets'])),'-warmup','1s',
           '-duration',str(cfg['duration'])+'s','-rate',str(rate),
           '-concurrency','128' if case=='wide' else '32']
    if case.startswith('h2'):
        cmd += ['-ca',work()/'m8-certs/ca.pem','-h2-conns',case[-1]]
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
            require(payload['event']==event,'generator protocol')
            return payload

        row['warmup'] = receive('ready')
        row['client_info'] = observed(client.pid,layout['client'])
        require(Path(f'/proc/{client.pid}/exe').resolve()==driver,'wrong client')
        row['warmup_origin'] = diff(initial,stats(origin))
        snapshots(row,group,origin,'before')
        roles = dict(servers=[c.proc.pid for c in group],client=[client.pid],origin=[backend.pid])
        monitor = Monitor(roles,client)
        try:
            monitor.start()
            before = stats(origin)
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
        row['upstream'] = diff(before,stats(origin))
        snapshots(row,group,origin,'after')
        signals.write(b'stop\n')
        require(client.wait(timeout=2)==0,'client exit')
    cpu = sum(s['user_s']+s['system_s'] for s in resources['servers'])
    row['cpu_us_per_ok'] = cpu*1e6/m['ok']
    row['cores'] = cpu/m['seconds']
    row['slo'] = passed(m,rate*cfg['duration']) if rate else None


def sample(folder,row,cfg,bins,backend,origin,endpoints,layout):
    j = row['job']
    row['binary'] = 'diag13' if j['group']=='diag' else 'score13'
    with serving(folder,row,bins[row['binary']],layout['product'],origin,endpoints) as group:
        if cfg['phase']=='smoke' or (cfg['phase']=='primary' and j['group']=='diag'):
            row['probes'] = [dict(parity=parity(port,origin),tls=secure(tls,work()/'m8-certs'))
                             for port,tls in sorted({(s['http'],s['tls']) for s in row['instances']})]
        # No request probes or reconnect attempts before a score.
        key = 'tls' if j['case'].startswith('h2') else 'http'
        targets = [s[key] for s in row['instances']]
        row['targets'] = (targets*2)[:2]
        if j['reverse']:
            row['targets'].reverse()
        row['prewarm'] = statuses(row['instances'])
        measure(folder,row,cfg,bins['driver'],group,backend,origin,layout)


def load_previous(phase,path):
    from m13_audit import linked
    if phase=='smoke':
        require(path is None,'unexpected predecessor')
        return None,None
    require(path is not None,'previous successful cycle required')
    prior = linked(path)
    require(prior['cfg']['phase']==('smoke' if phase=='primary' else 'primary'),'wrong phase')
    return prior,prior['decision']['branch'] if phase=='follow' else None


def follow_result(rows,branch):
    # The original promotion rules reject failed responses. Keep that decision
    # and expose within-width measurements, even when overload produced 503s.
    result = follow(rows,branch)
    if branch=='distribution' and any(r['metrics']['errors'] or r['warmup']['errors'] for r in rows):
        require([r['job'] for r in rows]==plan('follow',branch),'partial diagnostic')
        comparisons = {}
        for case in ('closed','wide'):
            a1,r1,r2,a2 = [_values(r) for r in rows if r['job']['case']==case]
            comparisons[case] = _json(_contrast([(r1,a1),(r2,a2)]))
        return dict(valid=False,recommendation=None,reasons=['diagnostic_only','http_503'],
                    contrasts=comparisons,quality_failures=[r['job'] for r in rows
                    if r['metrics']['errors'] or r['warmup']['errors']])
    return result


def run(start,args):
    from m13_audit import audit, audit_row, compare_meta
    phase,out = args.phase,args.output
    previous,branch = load_previous(phase,args.previous)
    cfg = config(phase,branch)
    layout = topology()
    record = out.with_name(out.stem+'-plan.json')
    request = dict(cfg=cfg,layout=layout,rules=RULES,validation=[
        'Verify gate, listener endpoint/FD/inode/euid/reuseport, workers and runtime-local ownership.',
        'Check budgets, status/traffic sums, sockets, origin counts, clock, CPU scopes and merged histograms.',
        'Score with score13, exclude diag13. Stop on invalid evidence. No reconnect, reseeding or retry.'],
        previous=digest(args.previous) if previous else None)
    if branch=='distribution':
        request['validation'].append('m13dist both widths. Count exact HTTP 503 as failures, verify 5xx '
                                     'at each set and exclude failures from success latency and RPS. No promotion.')
        request['test'] = ['m13dist.test','-test.v']
    require(not out.exists(),'choose unused output')
    print(phase,branch,len(cfg['jobs']),'windows, estimate',cfg['estimate_s'],'limit',cfg['budget_s'],flush=True)
    if args.dry_run:
        with record.open('x') as f:
            print(json.dumps(request,indent=2),file=f)
        print(record, *(f"{j['variant']}/{j['case']}/{j['group']}" for j in cfg['jobs']))
        return
    require(json.loads(record.read_text())==request,'dry run mismatch')
    data = restore(out,dict(schema='m13',cfg=cfg,complete=False,command=sys.argv[1:],
                            dry_run=digest(record),previous=request['previous']),False)

    def save():
        data.update(elapsed_s=time.monotonic()-start,updated=stamp())
        checkpoint(out,data)

    with exclusive():
        old = signal.signal(signal.SIGALRM,expire)
        signal.setitimer(signal.ITIMER_REAL,max(.01,cfg['budget_s']-3-(time.monotonic()-start)))
        try:
            with tempfile.TemporaryDirectory(dir=work(),prefix='m') as tmp:
                root = Path(tmp)
                data['meta'],bins = preflight(layout)
                if previous:
                    compare_meta(previous,data)
                if branch=='distribution':
                    bins['driver'] = work()/'m13dist'
                    data['distribution'] = dict(sha256=digest(bins['driver']),
                        sources={s:digest(HERE/s) for s in ('build_m13dist.sh','m13_dist.patch','m13_dist_test.go')},
                        test=subprocess.check_output([work()/'m13dist.test','-test.v'],text=True))
                if phase=='smoke':
                    from m13_lifecycle import check
                    run_regressions(data)
                    data['lifecycle'] = check(root,bins['score13'],layout['product'])
                    print('L1 regression and lifecycle',round(time.monotonic()-start,3),flush=True)
                with process([bins['rust']],root,layout['origin'],True) as backend:
                    if not select.select([backend.stdout],[],[],3)[0]:
                        raise TimeoutError('Rust origin')
                    addr = backend.stdout.readline().decode().strip()
                    require(addr.startswith(IP+':'),'wrong origin')
                    data['origin'] = dict(addr=addr,pid=backend.pid,info=observed(backend.pid,layout['origin']))
                    endpoints = ports(4)
                    for i,j in enumerate(cfg['jobs'],1):
                        row = data['pending'] = dict(job=j,started=stamp())
                        save()
                        with tempfile.TemporaryDirectory(dir=root,prefix='r') as trial:
                            sample(Path(trial),row,cfg,bins,backend,int(addr.split(':')[1]),endpoints,layout)
                        row['finished'] = stamp()
                        audit_row(row,data)
                        data['rows'].append(data.pop('pending'))
                        m = row['metrics']
                        print(i,j['variant'],j['case'],round(m['rps']),round(row['cpu_us_per_ok'],3),
                              m['p99_ms'],m['errors'],m['missed'],
                              [s['before']['connections'] for s in row['instances']],flush=True)
                require(backend.returncode in (0,-signal.SIGTERM),'origin exit')
            if phase=='primary':
                data['decision'] = selection([r for r in data['rows'] if r['job']['group']=='block'])
                print('selected branch',data['decision']['branch'])
            if phase=='follow':
                data['decision'] = follow_result([r for r in data['rows'] if r['job']['group']=='pair'],branch)
                print('recommendation',data['decision']['recommendation'],data['decision']['reasons'])
            data.update(complete=True,elapsed_s=time.monotonic()-start)
            audit(data)
        except BaseException as exc:
            data.update(complete=False,error=repr(exc))
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL,0)
            signal.signal(signal.SIGALRM,old)
            save()
            print('elapsed',round(data['elapsed_s'],3),flush=True)


if __name__=='__main__':
    start = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__,allow_abbrev=False)
    parser.add_argument('--phase',choices=['smoke','primary','follow'],required=True)
    parser.add_argument('--previous',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--dry-run',action='store_true')
    run(start,parser.parse_args())
