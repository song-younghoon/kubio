"""M16 controllers. Use M15 load, monitor, binary identity and isolated scopes."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

from experiment import checkpoint, digest, environment, exclusive, restore, stamp
from m8 import HERE, expire, work
from m8_report import require
from m8_server import ports, process
from m9 import local_config
from m11 import observed
from m11_cpu import topology
from m13_server import configure, statuses
from m14 import origin_for, measure
from m15 import sample, sources, TEST_CMDS as PRIOR_TESTS
import m16_equivalence
import m16_gate
from m16_plan import plan, RULES
import products

PREV = {'profile-a':None, 'profile-b':'profile-a', 'smoke':'profile-b',
        'primary':'smoke', 'follow':'primary', 'isolate':'primary'}
LIMIT = {'profile-a':34, 'profile-b':26, 'smoke':30, 'primary':150, 'follow':90, 'isolate':90}
TEST_CMDS = PRIOR_TESTS + [['python3','-B','tests/core.py']]


def config(phase,case=None):
    def pair(arm,mode):
        return [dict(variant=arm,case=c,group=mode,block=0,reverse=False)
                for c in ('closed','wide')]
    limit = LIMIT[phase]
    if phase=='smoke':
        return dict(phase=phase,budget_s=limit,jobs=[],estimate_s=29,equivalence_s=3,
                    gate_s=3,protocols_s=2,tests=TEST_CMDS,regression_s=17,cleanup_s=4)
    if phase.startswith('profile'):
        arm = phase[-1].upper()
        jobs = [pair(arm,k)[0] for k in ('local','reference')] if arm=='A' else []
        jobs += pair(arm,'alloc') + pair(arm,'clock')
    else:
        jobs = (pair('direct','calibration') if phase=='primary' else []) + plan(phase,case)
    reserve = 4 if phase.startswith('profile') else 12
    checks = 7 if phase=='isolate' else 0
    estimate = 5*len(jobs)+reserve+checks
    require(estimate<=limit,'budget')
    return dict(phase=phase,budget_s=limit,estimate_s=estimate,jobs=jobs,
                duration=3,warmup=1,setup_cleanup_s=len(jobs),reserve_s=reserve,
                isolated_case=case,checks_s=checks)


def inputs(phase,layout):
    root = work()
    arms = 'A' if phase=='profile-a' else ('ABC' if phase=='isolate' else 'AB')
    bins = dict(rust=root/'origin-target/release/rust-origin',driver=root/'m13dist',
                caddy=products.binary('caddy'),alloc=root/'counters.so')
    for arm in arms:
        bins[arm] = root/(arm+'16')
        if arm!='C':
            bins[arm+'clock'] = root/(arm+'clock')
    files = ['m16.py','m16_plan.py','m16_probe.rs','m16_probe.py','build_m16.sh',
             'm15.py','m15_plan.py','m15_profile.py','m15_report.py','m8_alloc.c','m15_alloc.patch',
             'm14.py','m14_audit.py','m13.py','m13_server.py','m13_audit.py','m12.py','m12_audit.py',
             'm11.py','m11_cpu.py','m10.py','m10_resources.py','m10_report.py','m9.py','m8.py',
             'm8_server.py','m8_report.py','experiment.py','products.py','run.py',
             'm10load/main.go','m12load.patch','m13load.patch','m13_dist.patch','build_m13dist.sh',
             'rust-origin/Cargo.toml','rust-origin/Cargo.lock','rust-origin/src/main.rs']
    if phase!='profile-a':
        files.append('m16_report.py')
    if phase not in ('profile-a','profile-b'):
        files += ['m16_equivalence.py','m15_equivalence.py','m16_gate.py','m14_gate.py',
                  'm12_lifecycle.py',*['../'+cmd[2] for cmd in TEST_CMDS]]
    meta = environment(bins,layout['allowed'],[root/'m8-certs'/p for p in ('leaf.pem','ca.pem')])
    meta['inputs'].update({name:digest(HERE/name) for name in files})
    meta['inputs'].update({k:digest(root/k) for k in
        ('hyper16/src/proto/h1/io.rs','hyper16/src/m16.rs','hyper16/src/lib.rs')})
    meta.update(layout=layout,perf_paranoid=Path('/proc/sys/kernel/perf_event_paranoid').read_text().strip(),
                sources={k:sources(root/k) for a in arms for k in ([a] if a=='C' else [a,'probe'+a])})
    require(meta['sources']['A']==sources(HERE.parent),'changed baseline')
    require(len(set(d['sha256'] for d in meta['executable'].values()))==len(bins),'duplicate binary')
    return meta,bins


def local(folder,row,cfg,bins,layout,endpoints):
    # Leave the identical origin running, verify zero requests at both boundaries.
    with origin_for(folder,row,bins,layout) as (backend,origin):
        sets = row['instances'] = configure(folder,'A',endpoints,origin)
        s, = sets
        path = Path(s['path'])
        file = path/'kubio.toml'
        s['config'] = local_config(s['config'])
        file.write_text(s['config'])
        s['sha256'] = digest(file)
        row.update(binary='A',targets=[s['http']]*2)
        cmd = ['prlimit','--nofile=4096:4096','--',bins['A'],'run','-c',file]
        with process(cmd,folder,layout['product'],True) as proc:
            end = time.monotonic()+1.5
            while not (path/'.kubio/kubio.toml.sock').is_socket():
                require(proc.poll() is None and time.monotonic()<end,'local startup')
                time.sleep(.003)
            rec = dict(pid=proc.pid,sha256=digest(Path('/proc')/str(proc.pid)/'exe'),
                       info=observed(proc.pid,layout['product']))
            row.update(processes=[rec],initial=statuses(sets),prewarm=statuses(sets))
            measure(folder,row,cfg,bins['driver'],[SimpleNamespace(proc=proc)],backend,origin,layout)
        rec.update(exit_code=proc.returncode,control_removed=not (path/'.kubio/kubio.toml.sock').exists())


def paired(root,data,bins,candidate,save):
    a,b = bins['A'],bins[candidate]
    data['equivalence'] = m16_equivalence.check(root,a,b)
    save()
    data['gate'] = {}
    m16_gate.check(root,a,b,data['gate'])
    save()
    if candidate=='C':
        m16_equivalence.validate(data['equivalence'])
        m16_gate.validate(data['gate'])


def smoke(root,data,bins,layout,save):
    paired(root,data,bins,'B',save)
    data['protocols'] = []
    for arm in 'AB':
        folder = root/('protocol'+arm)
        folder.mkdir()
        row = dict(job=dict(variant=arm,case='closed',group='protocol'))
        data['protocols'].append(row)
        sample(folder,row,data['cfg'],bins,layout,ports(2))
    save()
    data['tests'] = []
    for cmd in TEST_CMDS:
        start = time.monotonic()
        p = subprocess.run(cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,
                           env=dict(os.environ,KUBIO=str(bins['B']),TMPDIR=str(root)))
        output = p.stdout.replace(str(work()),'$KUBIO_WORK')
        data['tests'].append(dict(command=cmd,elapsed_s=time.monotonic()-start,code=p.returncode,
                                  sha256=digest(bins['B']),output=output))
        save()
        print(cmd[2],p.returncode,round(time.monotonic()-start,3),flush=True)


def links(out,phase):
    previous = {}
    case = None
    if PREV[phase]:
        from m16_report import replay
        path = out.with_name(PREV[phase]+'.json')
        result = replay(path)
        require(phase in result['next'],'predecessor failed or wrong branch')
        case = result.get('isolate_case')
        previous[path.name] = digest(path)
        names = ['design.json','candidate.patch']
        if phase=='isolate':
            names.extend(['isolate-design.json','reduced.patch'])
        for name in names:
            previous[name] = digest(out.with_name(name))
    return previous,case


def run(start,args):
    phase,out = args.phase,args.output
    require(out.name==phase+'.json' and not out.exists(),'use a fresh phase output')
    previous,case = links(out,phase)
    cfg,layout = config(phase,case),topology()
    meta,bins = inputs(phase,layout)
    record = out.with_name(phase+'-plan.json')
    dry = dict(cfg=cfg,layout=layout,previous=previous,rules=RULES,executables=meta['executable'],
               inputs=meta['inputs'],sources=meta['sources'],
               headroom='direct > peak proxy at each width, no CPU throttling, '
                        'origin <95% of two CPUs and driver <95% of four logical CPUs')
    print(phase,'estimate',cfg['estimate_s'],'limit',cfg['budget_s'],
          *(j['variant']+'/'+j['case']+'/'+j['group'] for j in cfg['jobs']),flush=True)
    if args.dry_run:
        with record.open('x') as f:
            print(json.dumps(dry,indent=2),file=f)
        return
    require(json.loads(record.read_text())==dry,'missing or stale dry run')
    data = restore(out,dict(schema='m16',cfg=cfg,meta=meta,complete=False,command=sys.argv[1:],
                            dry_run=digest(record),previous=previous),False)

    def save():
        data.update(elapsed_s=time.monotonic()-start,updated=stamp())
        checkpoint(out,data)

    with exclusive():
        old = signal.signal(signal.SIGALRM,expire)
        signal.setitimer(signal.ITIMER_REAL,max(.01,cfg['budget_s']-2.5-(time.monotonic()-start)))
        try:
            with tempfile.TemporaryDirectory(dir=work(),prefix='m') as tmp:
                root = Path(tmp)
                if phase=='smoke':
                    smoke(root,data,bins,layout,save)
                else:
                    if phase=='isolate':
                        paired(root,data,bins,'C',save)
                    endpoints = ports(2)
                    for i,j in enumerate(cfg['jobs'],1):
                        row = data['pending'] = dict(job=j,started=stamp())
                        save()
                        with tempfile.TemporaryDirectory(dir=root,prefix='r') as trial:
                            fn = local if j['group']=='local' else sample
                            fn(Path(trial),row,cfg,bins,layout,endpoints)
                        row['finished'] = stamp()
                        data['rows'].append(data.pop('pending'))
                        m = row['metrics']
                        print(i,j['variant'],j['case'],round(m['rps']),round(row['cpu_us_per_ok'],3),
                              m['p99_ms'],m['errors'],m['missed'],flush=True)
            data['complete'] = True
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
    parser.add_argument('--phase',choices=PREV,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--dry-run',action='store_true')
    run(start,parser.parse_args())
