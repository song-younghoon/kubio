"""M15. Fresh local processes, immutable dry runs, no automatic retries."""
import argparse
from contextlib import contextmanager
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
from m8_server import parity, ports, process, secure
from m11 import observed
from m11_cpu import topology
from m13 import measure as follow_measure
from m13_server import configure, statuses
from m14 import origin_for, measure, TESTS
from m15_plan import plan, RULES
import m15_profile
import products


PREV = {'profile-a':None, 'profile-b':'profile-a', 'smoke':'profile-b',
        'primary':'smoke', 'follow':'primary'}
LIMIT = {'profile-a':34, 'profile-b':26, 'smoke':30, 'primary':150, 'follow':90}
TEST_CMDS = TESTS + [['python3','-B','tests/tls.py','--h2'],['python3','-B','tests/http3.py']]


def config(phase):
    def pair(arm, mode):
        return [dict(variant=arm,case=c,group=mode,block=0,reverse=False)
                for c in ('closed','wide')]
    limit = LIMIT[phase]
    if phase=='smoke':
        return dict(phase=phase,budget_s=limit,jobs=[],estimate_s=28,equivalence_s=3,
                    protocols_s=2,tests=TEST_CMDS,regression_s=19,cleanup_s=4)
    if phase.startswith('profile'):
        arm = phase[-1].upper()
        jobs = (pair('A','pc') if arm=='A' else []) + pair(arm,'alloc') + pair(arm,'clock')
    else:
        jobs = (pair('direct','calibration') if phase=='primary' else []) + plan(phase)
    reserve = 4 if phase.startswith('profile') else 12
    estimate = 5*len(jobs)+reserve
    require(estimate<=limit,'budget')
    return dict(phase=phase,budget_s=limit,estimate_s=estimate,jobs=jobs,
                duration=3,warmup=1,setup_cleanup_s=len(jobs),reserve_s=reserve)


def sources(base):
    return {str(p.relative_to(base)):digest(p) for p in
            [base/'Cargo.toml',base/'Cargo.lock',*sorted((base/'src').rglob('*.rs'))]}


def inputs(phase,layout):
    root = work()
    arms = 'A' if phase=='profile-a' else 'AB'
    bins = dict(rust=root/'origin-target/release/rust-origin',driver=root/'m13dist',
                caddy=products.binary('caddy'))
    for arm in arms:
        bins[arm] = root/(arm+'15')
        bins[arm+'clock'] = root/(arm+'clock')
    bins.update(pc=root/'profile/profil.so',alloc=root/'profile/counters.so')
    files = ['m15.py','m15_plan.py','m15_profile.py','m15_probe.rs','m15_probe.py',
             'build_m15.sh','m15_alloc.patch','m8_alloc.c','tls_profile.py','tls_profile.c',
             'm14.py','m13.py','m13_server.py','m12.py','m11.py','m11_cpu.py','m10.py',
             'm10_resources.py','m8.py','m8_server.py','m8_report.py','experiment.py','products.py',
             'm10load/main.go','m12load.patch','m13load.patch','m13_dist.patch','build_m13dist.sh',
             'rust-origin/Cargo.toml','rust-origin/Cargo.lock','rust-origin/src/main.rs']
    if phase!='profile-a':
        files += ['m15_report.py','m14_audit.py','m13_audit.py','m12_audit.py','m10_report.py']
    if phase in ('smoke','primary','follow'):
        files += ['m15_equivalence.py','../tests/core.py',*['../'+cmd[2] for cmd in TEST_CMDS]]
    meta = environment(bins,layout['allowed'],[root/'m8-certs'/p for p in ('leaf.pem','ca.pem')])
    meta['inputs'].update({name:digest(HERE/name) for name in files})
    meta.update(layout=layout,perf_paranoid=Path('/proc/sys/kernel/perf_event_paranoid').read_text().strip(),
                sources={k:sources(root/k) for a in arms for k in (a,'probe'+a)})
    require(meta['sources']['A']==sources(HERE.parent),'changed baseline')
    require(len(set(d['sha256'] for d in meta['executable'].values()))==len(bins),'duplicate binary')
    return meta,bins


@contextmanager
def server(folder,row,bins,layout,origin,endpoints):
    j = row['job']
    arm,mode = j['variant'],j['group']
    key = row['binary'] = arm+'clock' if mode=='clock' else arm
    sets = row['instances'] = configure(folder,'A',endpoints,origin)
    path = Path(sets[0]['path'])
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
    j = row['job']
    with origin_for(folder,row,bins,layout) as (backend,origin):
        if j['variant']=='direct':
            row.update(binary='rust',instances=[],processes=[],targets=[origin]*2)
            measure(folder,row,cfg,bins['driver'],[],backend,origin,layout)
            return
        with server(folder,row,bins,layout,origin,endpoints) as group:
            if j['group']=='protocol':
                s = row['instances'][0]
                row.update(parity=parity(s['http'],origin), tls=secure(s['tls'],work()/'m8-certs'))
            else:
                fn = follow_measure if j['group']=='follow' else measure
                fn(folder,row,cfg,bins['driver'],group,backend,origin,layout)


def smoke(root,data,bins,layout,save):
    from m15_equivalence import check
    data['equivalence'] = check(root,bins['A'],bins['B'])
    save()
    data['protocols'] = []
    for arm in 'AB':
        folder = root/arm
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


def run(start,args):
    phase,out = args.phase,args.output
    require(out.name==phase+'.json' and not out.exists(),'use a fresh phase output')
    cfg,layout = config(phase),topology()
    prev = PREV[phase]
    previous = {}
    if prev:
        path = out.with_name(prev+'.json')
        from m15_report import replay
        result = replay(path)
        require(result['advance'],'previous gate failed')
        previous[prev] = digest(path)
    if phase!='profile-a':
        for name in ('hypothesis.json','candidate.patch'):
            previous[name] = digest(out.with_name(name))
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
    data = restore(out,dict(schema='m15',cfg=cfg,meta=meta,complete=False,command=sys.argv[1:],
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
                    endpoints = ports(2)
                    for i,j in enumerate(cfg['jobs'],1):
                        row = data['pending'] = dict(job=j,started=stamp())
                        save()
                        with tempfile.TemporaryDirectory(dir=root,prefix='r') as trial:
                            sample(Path(trial),row,cfg,bins,layout,endpoints)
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
