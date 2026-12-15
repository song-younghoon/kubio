"""Offline source reconstruction and evidence checks for the recorded M18 decision."""
import argparse
import io
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from experiment import digest
from m8 import HERE, work
from m8_report import require
from m15 import sources
from m16_verify import apply
from m17_report import read
from m17_verify import verify as verify_prior
from m18_report import replay
from m18_samples import write


def heap_check(path,meta,choice):
    report = read(path)
    plan = read(path.with_name('heap-plan.json'))
    require(choice['heap_sha256']==digest(path) and report['complete'] and report['plan']==plan and
            plan['follow']==choice['last_sha256'] and 0<report['elapsed_s']<=plan['budget_s'] and
            all(digest(HERE/f)==h for f,h in plan['inputs'].items()), 'heap plan')
    for arm in 'AX':
        row = report[arm]
        require(plan['binaries'][arm]==row['sha256']==meta['executable'][arm]['sha256'] and
                not row['errors'] and row['entries']==1024 and row['exit']==0 and row['removed'],
                'heap fixture')
        points = row['points']
        require([x['label'] for x in points]==['start',*map(str,range(1,9)),'trim'], 'heap rounds')
        for i,x in enumerate(points):
            s = x['status']
            require(s['requests_total']==128*min(i,8) and s['active_requests']==s['connections']==
                    s['rejected_total']==0 and x['fds']==points[0]['fds'] and
                    x['used']>0 and x['free']>=0 and x['mapped']>=0, 'heap ledger')


def verify(repo,binary=None):
    r = HERE/'results/m18'
    last, = (p for p in ('follow','isolate') if (r/(p+'.json')).exists())
    meta = read(r/(last+'.json'))['meta']
    arms = meta['sources']
    start = read(r/'start.json')
    for k,v in arms['A'].items():
        require(v==start['sha256'][k], 'wrong baseline '+k)
    for k,v in meta['inputs'].items():
        if k not in ('ca.pem','leaf.pem'):
            require(digest(HERE/k)==v, 'changed input '+k)
    for k,v in read(r/'design.json')['inputs'].items():
        require(digest(r/k)==v,'changed diagnosis '+k)
    require(digest(HERE/'m18_plan.py')==read(r/'design.json')['rules'], 'rule drift')
    for phase in ('diag','smoke','primary',last):
        result = replay(r/(phase+'.json'))
        require(result==read(r/(phase+'-summary.json')), 'summary '+phase)
    paths = [r/(phase+'.json') for phase in ('diag','primary',last)]
    csv = io.StringIO()
    write(paths,csv)
    require(csv.getvalue()==(r/'samples.csv').read_text(),'sample drift')
    choice = read(r/'decision.json')
    chosen = choice['product']
    require(chosen in ('A','X') and (chosen=='A' or result['eligible_for_review']),
            'ineligible release')
    require(choice['last_sha256']==digest(paths[-1]),'decision input')
    if chosen=='X':
        heap_check(r/'heap.json',meta,choice)
    require(sources(repo)==arms[chosen], 'product changed')
    if binary:
        require(digest(binary)==meta['executable'][chosen]['sha256'], 'binary changed')
    with TemporaryDirectory(dir=work()) as tmp:
        base = Path(tmp)
        for k in arms[chosen]:
            (base/k).parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(repo/k,base/k)
        if chosen=='X':
            apply(base,r/'candidate.patch',reverse=True)
        require(sources(base)==arms['A'],'could not restore A')
        verify_prior(base,None)
        for name,target in [('connect','C'),('transfer','T'),('candidate','X')]+(
                [('reduced','Y')] if last=='isolate' else []):
            patch = r/(name+'.patch')
            apply(base,patch)
            require(sources(base)==arms[target],name)
            if target=='T':
                apply(base,r/'connect-on-transfer.patch')
                require(sources(base)==arms['B'],'T+C is not B')
                apply(base,HERE/'results/m17/candidate.patch',reverse=True)
            else:
                apply(base,patch,reverse=True)
            require(sources(base)==arms['A'],'round trip '+name)
    return dict(product=chosen, release=meta['executable'][chosen], sources=arms[chosen],
                last=last, samples=len(csv.getvalue().splitlines())-1,
                reasons=result['performance']['reasons'])


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo',default=HERE.parent,type=Path)
    parser.add_argument('--binary',type=Path)
    args = parser.parse_args()
    print(json.dumps(verify(args.repo,args.binary),indent=2))
