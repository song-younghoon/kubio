"""M18 bounded local measurements. One fresh, hash-linked run per phase."""
import argparse
import json
from pathlib import Path
import signal
import sys
import tempfile
import time

from experiment import checkpoint, digest, environment, exclusive, restore, stamp
from m8 import HERE, expire, work
from m8_report import require
from m8_server import ports
from m11_cpu import topology
from m15 import sources
import m16
import m17
import m17_drain
import m17_wire
from m17_report import read
from m18_plan import RULES, plan, duration, body_bytes
import products

PREV = dict(diag=None, smoke='diag', primary='smoke', follow='primary', isolate='primary')
LIMIT = dict(diag=85, smoke=30, primary=135, follow=80, isolate=80)


def config(phase,case=None):
    if phase=='smoke':
        return dict(phase=phase, jobs=[], estimate_s=29, budget_s=30, tests=m16.TEST_CMDS,
                    drain_s=4, wire_s=2, mux_s=3, equivalence_gate_protocol_s=3,
                    regression_s=15, cleanup_s=2)
    calibration = {'primary':['closed','wide'], 'follow':['closed']}.get(phase,[])
    jobs = [dict(variant='direct',group='calibration',case=k,block=0,reverse=False)
            for k in calibration] + plan(phase,case)
    seconds = duration(phase)
    setup = .75*len(jobs)
    checks = 8 if phase=='isolate' else 0
    estimate = len(jobs)*(seconds+1)+setup+checks+8
    require(estimate<=LIMIT[phase],'phase budget')
    return dict(phase=phase,jobs=jobs,isolated_case=case,duration=seconds,warmup=1,
                setup_cleanup_s=setup,checks_s=checks,reserve_s=8,estimate_s=estimate,
                budget_s=LIMIT[phase])


def inputs(phase,layout):
    root = work()
    arms = 'ACTB'+('' if phase=='diag' else 'XY' if phase=='isolate' else 'X')
    bins = dict(rust=root/'origin-target/release/rust-origin',driver=root/'m17load',
                caddy=products.binary('caddy'))
    folders = list(arms)
    for arm in arms:
        bins[arm] = root/(arm+'18')
        if arm in 'ACTB':
            folders.append('probe'+arm)
            bins[arm+'clock'] = root/(arm+'clock')
    meta = environment(bins,layout['allowed'],[root/'m8-certs'/p for p in ('ca.pem','leaf.pem')])
    files = [k for k in read(HERE/'results/m17/follow-plan.json')['inputs']
             if k not in ('ca.pem','leaf.pem') and not k.startswith(('hyper-','hyper-util-'))]
    files.extend(['m18.py','m18_build.py','m18_plan.py','m17_plan.py','m16_report.py',
                  'm17_report.py','m17.py'])
    if phase!='diag':
        files.extend(['m18_mux.py','m18_report.py'])
    meta['inputs'].update({k:digest(HERE/k) for k in files})
    dep = root/'hyper-util-0.1.22'
    meta['probe_files'] = {str(f.relative_to(dep)):digest(f) for f in (dep/'src').rglob('*.rs')}
    meta.update(layout=layout,sources={k:sources(root/k) for k in folders})
    prior = read(HERE/'results/m17/primary-plan.json')
    require(meta['sources']['A']==sources(HERE.parent) and
            all(meta['sources'][k]==prior['sources'][k] for k in 'AB'),'baseline changed')
    require(len(set(v['sha256'] for v in meta['executable'].values()))==len(bins),'duplicate builds')
    return meta,bins


def sample(folder,row,cfg,bins,layout,endpoints):
    # M17 used 64 KiB in "primary closed"; M18 uses it only in "follow closed".
    # Adapt the fixture before setup. Preserve the M18 job and actual launch commands.
    job = row['job']
    profile = cfg['phase']=='diag'
    fixture = 'primary' if body_bytes(cfg['phase'],job['case'])==65536 else 'follow'
    key = job['variant']+('clock' if profile else '')
    row['job'] = dict(job,group=fixture,variant=key)
    try:
        m17.sample(folder,row,dict(cfg,phase=fixture),bins,layout,endpoints)
    finally:
        row['job'] = job
    if profile:
        instance, = row['instances']
        a,b = instance['before'],instance['after']
        row['profile'] = {k[4:]:b[k]-v for k,v in a.items() if k.startswith('m18_')}


def links(out,phase):
    prev = PREV[phase]
    case = None
    names = ['connect.patch','transfer.patch','connect-on-transfer.patch']
    if prev:
        from m18_report import replay
        names.extend([prev+'.json','design.json','candidate.patch'])
        prior = replay(out.with_name(prev+'.json'))
        require(prior['next']==[phase], 'wrong branch')
        if phase=='isolate':
            names.extend(['isolate-design.json','reduced.patch'])
            case = read(out.with_name('isolate-design.json'))['case']
    return {name:digest(out.with_name(name)) for name in names},case


def smoke(root,data,bins,layout,save):
    import m18_mux
    a,x = bins['A'],bins['X']
    # The reused M16/M17 two-arm fixtures call the second arm B locally.
    data['fixture_arms'] = dict(A='A',B='X')
    data['wire'] = m17_wire.check(root,a,x)
    save()
    m17_wire.validate(data['wire'])
    data['drain'] = {}
    m17_drain.check(root,a,x,data['drain'])
    save()
    m17_drain.validate(data['drain'])
    data['mux'] = m18_mux.check(root,a,x)
    save()
    m18_mux.validate(data['mux'])
    m16.smoke(root,data,dict(bins,B=x),layout,save)


def run(start,args):
    phase,out = args.phase,args.output
    require(out.name==phase+'.json' and not out.exists(),'use a fresh phase output')
    previous,case = links(out,phase)
    cfg,layout = config(phase,case),topology()
    meta,bins = inputs(phase,layout)
    record = out.with_name(phase+'-plan.json')
    dry = dict(cfg=cfg,layout=layout,previous=previous,rules=RULES,executables=meta['executable'],
               inputs=meta['inputs'],sources=meta['sources'],probe_files=meta['probe_files'],
               headroom='direct > peak in primary and medium, no throttling, origin <1.9 and driver <3.8 cores')
    if phase=='smoke':
        dry['drain'] = m17_drain.plan(bins['A'],bins['X'])
    print(phase,'estimate',cfg['estimate_s'],'limit',cfg['budget_s'],'windows',len(cfg['jobs']),flush=True)
    if args.dry_run:
        with record.open('x') as f:
            print(json.dumps(dry,indent=2),file=f)
        return
    require(read(record)==dry,'missing or stale dry run')
    data = restore(out,dict(schema='m18',cfg=cfg,meta=meta,complete=False,command=sys.argv[1:],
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
                if phase=='isolate':
                    data['wire'] = m17_wire.check(root,bins['A'],bins['Y'])
                    save()
                    m17_wire.validate(data['wire'])
                    m16.paired(root,data,bins,'Y',save)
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
                          m['p99_ms'],m['errors'],m['missed'],row['upstream'],row.get('profile',''),flush=True)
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
