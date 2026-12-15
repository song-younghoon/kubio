"""M14. Run exactly one planned cycle, with a hash-linked predecessor."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time

from experiment import checkpoint, digest, environment, exclusive, restore, stamp
from m8 import HERE, expire, work
from m8_report import require
from m8_server import IP, parity, ports, process, secure, stats
from m10 import diff
from m10_resources import Monitor
from m11 import observed
from m11_cpu import ticks, topology, usage
from m12 import snapshots
from m13 import throttling
from m13_server import statuses
from m14_plan import RULES, WIDTH, plan
from m14_server import serving, snapshot
import products

PREV = dict(smoke=None, cause='smoke', score='cause')
TESTS = [['python3','-B','tests/'+name+'.py'] for name in ('proxy','proxy_grpc','reload')]


def config(phase):
    if phase == 'smoke':
        return dict(phase=phase, budget_s=30, estimate_s=29, tests=TESTS,
            regression_s=14, gate_s=8, protocols_s=3, cleanup_reserve_s=4,
            jobs=[], controlled_header_ms=650,
            checks=['M13 schema preflight', 'direct 129 barrier', 'A/L/G boundaries in both directions',
                    'cancel, body interruption, passive health, transport, timeout, drain',
                    'A/L/G HTTP, HTTPS, h2', 'product proxy, gRPC, reload'])
    cause = phase == 'cause'
    calibration = [] if cause else [dict(variant='direct', group='calibration', case=k,
                                         block=0, reverse=False) for k in WIDTH]
    jobs = calibration + plan(phase)
    seconds, limit = (4,120) if cause else (3,180)
    estimate = len(jobs)*(1+seconds+1)+20
    require(estimate <= limit, 'time budget')
    return dict(phase=phase, jobs=jobs, warmup=1, duration=seconds, setup_cleanup_s=len(jobs),
                reserve_s=20, budget_s=limit, estimate_s=estimate)


def preflight(layout):
    root = work()
    bins = dict(kubio=products.binary('kubio'), caddy=products.binary('caddy'),
                rust=root/'origin-target/release/rust-origin', driver=root/'m13dist',
                score14=root/'score14', diag14=root/'diag14')
    meta = environment(bins, layout['allowed'], [root/'m8-certs'/s for s in ('ca.pem','leaf.pem')])
    files = ['build_m14.sh','m14.rs','m14_runtime.patch','m14.py','m14_audit.py','m14_server.py',
             'm14_plan.py','m14_gate.py','build_m13dist.sh','m13_dist.patch','m13load.patch',
             'm13_runtime.patch','m13_diag.patch','m13.py','m13_audit.py','m13_server.py',
             'm12.py','m12_audit.py','m12_runtime.rs','m12_runtime.patch','m12_diag.rs',
             'm12_diag.patch','m12_lifecycle.py','m12load.patch','m10load/main.go','m11.py','m11_cpu.py',
             'm10.py','m10_report.py','m10_resources.py','m8.py','m8_server.py','m8_report.py',
             'products.py','run.py','experiment.py','../tests/tls.py','../tests/proxy.py',
             '../tests/proxy_grpc.py','../tests/reload.py','rust-origin/src/main.rs',
             'rust-origin/Cargo.toml','rust-origin/Cargo.lock','../Cargo.toml','../Cargo.lock']
    meta['inputs'].update({s:digest(HERE/s) for s in files})
    meta.update(layout=layout, euid=os.geteuid())
    require(meta['executable']['score14']!=meta['executable']['diag14'], 'instrumentation')
    return meta,bins


@contextmanager
def origin_for(folder,row,bins,layout):
    with process([bins['rust']],folder,layout['origin'],True) as backend:
        if not select.select([backend.stdout],[],[],3)[0]:
            raise TimeoutError('Rust origin')
        addr = backend.stdout.readline().decode().strip()
        require(addr.startswith(IP+':'), 'non-local origin')
        row['origin'] = dict(addr=addr, pid=backend.pid, info=observed(backend.pid,layout['origin']))
        yield backend,int(addr.split(':')[1])
    require(backend.returncode in (0,-signal.SIGTERM), 'origin exit')


def smoke(root,data,bins,layout,save):
    from m14_gate import check
    from m14_audit import prior_schema
    data['preflight'] = prior_schema()
    data['gate'] = {}
    check(root,bins['diag14'],layout,data['gate'])
    save()
    print('controlled', data['gate']['elapsed_s'], flush=True)
    data['protocols'] = []
    for v in 'ALG':
        folder = root/('protocol'+v)
        folder.mkdir()
        row = dict(job=dict(variant=v, group='protocol'))
        data['protocols'].append(row)
        with origin_for(folder,row,bins,layout) as (_,origin):
            with serving(folder,row,bins['score14'],layout['product'],origin,ports(4)):
                s = row['instances'][0]
                row.update(parity=parity(s['http'],origin), tls=secure(s['tls'],work()/'m8-certs'))
    save()
    data['tests'] = []
    for cmd in TESTS:
        start = time.monotonic()
        p = subprocess.run(cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
        output = p.stdout.replace(str(work()),'$KUBIO_WORK')
        data['tests'].append(dict(command=cmd,elapsed_s=time.monotonic()-start,
                                  code=p.returncode,output=output))
        save()
        print(cmd[-1], p.returncode, round(time.monotonic()-start,3),flush=True)
        require(not p.returncode,output[-900:])


def measure(folder,row,cfg,driver,group,backend,origin,layout):
    case = row['job']['case']
    diagnostic = row['job']['group']=='cause'
    cmd = [driver,'-ports',','.join(map(str,row['targets'])),'-warmup','1s',
           '-duration',str(cfg['duration'])+'s','-rate','0','-concurrency',str(WIDTH[case])]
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
        if diagnostic:
            row['warmup_slots'] = snapshot(group[0],reset=True)
        roles = dict(servers=[c.proc.pid for c in group] or [backend.pid],
                     client=[client.pid],origin=[backend.pid] if group else [])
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
            if diagnostic:
                row['mid_slots'] = snapshot(group[0])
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
    row['slo'] = None


def sample(folder,row,cfg,bins,layout,endpoints):
    j = row['job']
    with origin_for(folder,row,bins,layout) as (backend,origin):
        if j['variant']=='direct':
            row.update(binary='rust',instances=[],processes=[],targets=[origin]*2)
            measure(folder,row,cfg,bins['driver'],[],backend,origin,layout)
            return
        row['binary'] = 'diag14' if j['group']=='cause' else 'score14'
        with serving(folder,row,bins[row['binary']],layout['product'],origin,endpoints) as group:
            row['targets'] = [row['instances'][0]['http']]*2
            row['prewarm'] = statuses(row['instances'])
            measure(folder,row,cfg,bins['driver'],group,backend,origin,layout)


def request(cfg,layout,previous):
    return dict(cfg=cfg, layout=layout, previous=previous, rules=RULES, validation=[
        'Same release binaries and resource budgets, A 128, L 64+64, G one shared 128. Queue and retry zero.',
        'Single port in both L2s. Fresh server, origin and sockets. No reroll. No skip or resume.',
        'Reconcile clients, status, body, histograms, per-owner permits, origin and CPU windows.',
        'At 128 diagnose only with diag14. Partition warmup before steady-state. Never score those rows.',
        'In score calibrate each width directly once, outside comparisons. Hold on insufficient headroom.',
        'Stop on incomplete evidence, permit leak, or failed A/G response. No additional phases.'])


def run(start,args):
    from m14_audit import audit, audit_row, decision, linked
    phase,out = args.phase,args.output
    cfg,layout = config(phase),topology()
    require(out.name==phase+'.json' and not out.exists(), 'use a new folder with <phase>.json')
    prior = PREV[phase]
    prev_path = out.with_name(prior+'.json') if prior else None
    previous = linked(prev_path) if prior else None
    if previous:
        require(previous['decision']['advance'], 'correctness gate not met')
    record = out.with_name(phase+'-plan.json')
    dry = request(cfg,layout,digest(prev_path) if previous else None)
    print(phase,'estimate',cfg['estimate_s'],'limit',cfg['budget_s'],
          *(j['variant']+'/'+j['case'] for j in cfg['jobs']),flush=True)
    if args.dry_run:
        with record.open('x') as f:
            print(json.dumps(dry,indent=2),file=f)
        return
    require(json.loads(record.read_text())==dry, 'missing or stale dry run')
    data = restore(out,dict(schema='m14',cfg=cfg,complete=False,command=sys.argv[1:],
                            dry_run=digest(record),previous=dry['previous']),False)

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
                    require(previous['meta']==data['meta'], 'inputs or equipment changed')
                if not prior:
                    smoke(root,data,bins,layout,save)
                else:
                    endpoints = ports(4)
                    for i,j in enumerate(cfg['jobs'],1):
                        row = data['pending'] = dict(job=j,started=stamp())
                        save()
                        with tempfile.TemporaryDirectory(dir=root,prefix='r') as trial:
                            sample(Path(trial),row,cfg,bins,layout,endpoints)
                        row['finished'] = stamp()
                        audit_row(row,data)
                        data['rows'].append(data.pop('pending'))
                        m = row['metrics']
                        print(i,j['variant'],j['case'],round(m['rps']),round(row['cpu_us_per_ok'],3),
                              m['p99_ms'],m['errors'],m['missed'],
                              [s['before']['connections'] for s in row['instances']],flush=True)
            data['decision'] = decision(data)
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
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--phase',choices=PREV,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--dry-run',action='store_true')
    run(start,parser.parse_args())
