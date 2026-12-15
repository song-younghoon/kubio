"""M19. Hash-linked dry runs, L1 release fixtures and bounded L2 windows."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

from experiment import checkpoint, digest, environment, exclusive, restore, stamp
from m8 import HERE, expire, work
from m8_report import require
from m8_server import ports
from m11_cpu import topology
from m15 import sources
from m16 import TEST_CMDS
from m17_report import read
import m16_equivalence
import m16_gate
import m17_wire
import m17_drain
import m18_mux
import m19_train
from m19_sample import sample
from m19_report import RULES, LIMIT, jobs, report
import products

PREV = dict(smoke=None, screen='smoke', primary='screen', follow='primary')
SUITE = TEST_CMDS[1:]+[['python3','-B','tests/files.py']]
TARGET = 'x86_64-unknown-linux-gnu'


def config(phase, full=False):
    if phase=='smoke':
        return dict(phase=phase,budget_s=25,jobs=[],pairs_s=10,tests_s=11,cleanup_s=3,estimate_s=24,
                    suites={a:SUITE for a in 'ALP'} | {'proxy':TEST_CMDS[:1]})
    schedule = jobs(phase,full)
    warm,seconds = dict(screen=(1,2),primary=(1,3),follow=(.5,2))[phase]
    setup = .75*len(schedule)
    estimate = (warm+seconds)*len(schedule)+setup+6
    require(estimate<=LIMIT[phase],'budget')
    return dict(phase=phase, jobs=schedule, warmup=warm, duration=seconds, setup_cleanup_s=setup,
                reserve_s=6, estimate_s=estimate, budget_s=LIMIT[phase])


def check_fixtures(data):
    hashes = {a:d['sha256'] for a,d in data['meta']['executable'].items()}
    require(set(data['pairs'])=={'L','P'},'missing L1')
    for arm,pair in data['pairs'].items():
        m16_equivalence.validate(pair['equivalence'])
        m16_gate.validate(pair['gate'])
        m17_wire.validate(pair['wire'])
        m18_mux.validate(pair['mux'])
        m17_drain.validate(pair['drain'])
        for alias,real in zip('AB',('A',arm)):
            require(hashes[real]==pair['equivalence'][alias]['sha256']==
                    pair['gate']['trials'][alias]['sha256']==pair['wire'][alias]['sha256']==
                    pair['mux']['A' if alias=='A' else 'X']['sha256']==pair['drain']['plan']['binaries'][alias],
                    'unrecognized release')
    require(data['tests'].keys()==data['cfg']['suites'].keys(),'missing suite')
    for arm,results in data['tests'].items():
        require([s['command'] for s in results]==data['cfg']['suites'][arm] and
                all(s['code']==0 and s['sha256']==hashes['P' if arm=='proxy' else arm]
                    for s in results),'integration failure '+arm)
    return dict(passed=True, suites=list(data['tests']),
                returns={a:m17_drain.summary(p['drain']) for a,p in data['pairs'].items()})


def smoke(root,data,bins,save):
    data['pairs']={}
    for arm in 'LP':
        pair=data['pairs'][arm]={}
        folder=root/arm
        folder.mkdir()
        for key,mod in [('equivalence',m16_equivalence),('gate',m16_gate),('wire',m17_wire),
                        ('mux',m18_mux),('drain',m17_drain)]:
            pair[key]=mod.check(folder,bins['A'],bins[arm])
            save()
            mod.validate(pair[key])
            print(arm,key,round(data['elapsed_s'],2),flush=True)

    # Only proxy.py binds the fixed example ports. All other fixtures use ephemeral ports.
    def run_suite(key):
        exe=bins['P' if key=='proxy' else key]
        records=[]
        for cmd in data['cfg']['suites'][key]:
            start=time.monotonic()
            proc=subprocess.run(cmd,env=dict(os.environ,KUBIO=str(exe),KUBIO_LEAN=str(bins['lean']),
                                TMPDIR=str(root)),stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
            records.append(dict(command=cmd,code=proc.returncode,sha256=digest(exe),
                                elapsed_s=time.monotonic()-start,output=proc.stdout))
        return key,records

    with ThreadPoolExecutor(4) as pool:
        data['tests']=dict(pool.map(run_suite,data['cfg']['suites']))
    save()
    check_fixtures(data)


def previous(out,phase):
    names=['rules.json','inputs.json','A.json','I.json','L.json','P.json','verified.json',
           'train.json','training.json','profile.json']
    prior=PREV[phase]
    selected=None
    full=False
    if prior:
        names += [prior+'.json',prior+'-summary.json']
        base=out.with_name(prior+'.json')
        result=replay(base)
        require(result==read(out.with_name(prior+'-summary.json')),'predecessor summary')
        selected=result.get('selected')
        full=phase=='follow' and result['passed']
    return {n:digest(out.with_name(n)) for n in names},selected,full


def evidence(out,meta,selected):
    def get(name):
        return read(out.with_name(name+'.json'))
    training=get('training')
    manifest=get('profile')
    m19_train.validate(manifest['run'])
    exe=meta['executable']
    require(get('rules')['rules']==RULES and get('rules')['training']==digest(out.with_name('training.json'))
            and all(manifest[k]==v for k,v in get('train').items())
            and all(manifest[k]==v for k,v in training.items())
            and manifest['instrument']==get('I') and manifest['run']['sha256']==get('I')['sha256']
            and manifest['profile_sha256']==get('P')['profile_sha256'] and
            get('P')['manifest']==get('verified')['manifest']==digest(out.with_name('profile.json'))
            and get('verified')['sha256']==exe['P']['sha256'] and
            manifest['run']['ca_sha256']!=meta['inputs']['ca.pem'],'PGO inputs')
    for arm in 'ALP':
        d=get(arm)
        require(d['arm']==arm and d['sha256']==exe[arm]['sha256'] and d['bytes']==exe[arm]['bytes']
                and d['inputs']==get('inputs')==training['inputs'] and
                d['inputs']['product']==meta['sources'],'product input drift')
    if selected:
        require(exe['X']==exe[selected],'switched candidate')


def replay(out):
    raw=read(out)
    phase=raw['cfg']['phase']
    previous_hashes,choice,full=previous(out,phase)
    plan=out.with_name(phase+'-plan.json')
    meta=raw['meta']
    require(raw['complete'] and raw['schema']=='m19' and raw['dry_run']==digest(plan) and
            raw['cfg']==config(phase,full) and raw['previous']==previous_hashes and
            read(plan)==dict(cfg=raw['cfg'],previous=previous_hashes,meta=meta,rules=RULES) and
            0<raw['elapsed_s']<=raw['cfg']['budget_s'],'plan mismatch')
    evidence(out,meta,choice)
    if phase=='smoke':
        return check_fixtures(raw)
    return report(raw)


def run(start, args):
    phase,out=args.phase,args.output
    require(out.name==phase+'.json' and not out.exists(),'use a fresh phase output')
    links,choice,full=previous(out,phase)
    cfg,layout=config(phase,full),topology()
    w=work()
    bins={a:w/a/('' if a=='A' else TARGET)/'release/kubio' for a in 'ALP'}
    bins.update(rust=w/'origin19-target/release/rust-origin',driver=w/'m19load',
                caddy=products.binary('caddy'),lean=w/'target/release/kubio')
    if choice:
        bins.update(A1=bins['A'],A2=bins['A'],X=bins[choice])
    files=[w/'m8-certs'/n for n in ('ca.pem','leaf.pem')]
    meta=environment(bins,layout['allowed'],files)
    meta.update(layout=layout,sources=sources(HERE.parent),sizes={a:bins[a].stat().st_size for a in 'ALP'})
    for pattern in ('m*.py','experiment.py','run.py','*load.patch','*origin.patch','build_m19tools.sh',
                    '../tests/*.py','../scripts/release*.py'):
        meta['inputs'].update({str(p.relative_to(HERE)):digest(p) for p in HERE.glob(pattern)})
    evidence(out,meta,choice)
    if PREV[phase]:
        last=read(out.with_name(PREV[phase]+'.json'))['meta']
        require(all(meta[k]==last[k] for k in ('layout','inputs','sources','production_sha256','git','go',
                                              'rust','cpu','python','platform','openssl')) and
                all(meta['executable'][k]==v for k,v in last['executable'].items()),'phase drift')
    dry=dict(cfg=cfg,previous=links,meta=meta,rules=RULES)
    record=out.with_name(phase+'-plan.json')
    print(phase,'estimate',cfg['estimate_s'],'limit',cfg['budget_s'],'jobs',len(cfg['jobs']),flush=True)
    if args.dry_run:
        with record.open('x') as f:
            print(json.dumps(dry,indent=2),file=f)
        return
    require(read(record)==dry,'missing or stale dry run')
    data=restore(out,dict(schema='m19',cfg=cfg,meta=meta,previous=links,complete=False,
                           command=sys.argv[1:],dry_run=digest(record)),False)

    def save():
        data.update(elapsed_s=time.monotonic()-start,updated=stamp())
        checkpoint(out,data)

    with exclusive():
        old=signal.signal(signal.SIGALRM,expire)
        signal.setitimer(signal.ITIMER_REAL,max(.01,cfg['budget_s']-2.5-(time.monotonic()-start)))
        try:
            with tempfile.TemporaryDirectory(dir=w,prefix='m') as tmp:
                root=Path(tmp)
                if phase=='smoke':
                    smoke(root,data,bins,save)
                endpoints=ports(2)
                for i,j in enumerate(cfg['jobs'],1):
                    row=data['pending']=dict(job=j,started=stamp())
                    save()
                    with tempfile.TemporaryDirectory(dir=root,prefix='r') as trial:
                        sample(Path(trial),row,cfg,bins,layout,endpoints)
                    row['finished']=stamp()
                    data['rows'].append(data.pop('pending'))
                    m=row['metrics']
                    print(i,j['variant'],j['case'],round(m['rps']),round(row['cpu_us_per_ok'],3),
                          m['p99_ms'],m['errors'],m['missed'],flush=True)
            data['complete']=True
        except BaseException as exc:
            data.update(complete=False,error=repr(exc))
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL,0)
            signal.signal(signal.SIGALRM,old)
            save()
            print('elapsed',round(data['elapsed_s'],3),flush=True)


if __name__=='__main__':
    start=time.monotonic()
    parser=argparse.ArgumentParser(description=__doc__,allow_abbrev=False)
    parser.add_argument('--phase',choices=PREV)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--dry-run',action='store_true')
    parser.add_argument('--replay',action='store_true')
    args=parser.parse_args()
    if args.replay:
        print(json.dumps(replay(args.output),indent=2))
    else:
        run(start,args)
