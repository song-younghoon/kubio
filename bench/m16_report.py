"""Recompute M16 measurements from linked captures. No live requests."""
import argparse
import json
from pathlib import Path
import tomllib

from experiment import digest
from m8_report import parity, require
from m9 import local_config
from math import isclose
from m13_audit import client
from m15_profile import summary
from m15_report import check_row, identity
from m16 import PREV, TEST_CMDS, config
import m16_equivalence
import m16_gate
from m16_plan import RULES, evaluate
from m16_probe import FIELDS
from run import sha


def paired(data,arm):
    eq,gate = data['equivalence'],data['gate']
    m16_equivalence.validate(eq)
    m16_gate.validate(gate)
    for label,product in zip('AB',('A',arm),strict=True):
        h = data['meta']['executable'][product]['sha256']
        require(eq[label]['sha256']==gate['trials'][label]['sha256']==h,'wrong paired binary')
    return dict(exchanges=len(eq['inputs']),origin_calls=len(eq['A']['origin']),
                admission=gate['origin_entries'],gate_seconds=gate['elapsed_s'])


def smoke(data):
    checks = paired(data,'B')
    meta = data['meta']
    for arm,r in zip('AB',data['protocols'],strict=True):
        require(r['job']['variant']==arm,'protocol coverage')
        identity(r,meta)
        parity(dict(job=dict(product='kubio'),parity=r['parity'],tls=r['tls'],
                    configs={0:r['instances'][0]['sha256']}))
    require([test['command'] for test in data['tests']]==TEST_CMDS and
            all(test['code']==0 and test['sha256']==meta['executable']['B']['sha256']
                for test in data['tests']),'integration regression')
    return dict(next=['primary'],checks=checks,regressions=len(TEST_CMDS))


def local(r,meta,proxy):
    # The idle local-control origin can legitimately use zero CPU.
    t,m = r['window_ns'],r['metrics']
    for role in ('servers','origin','client'):
        process, = r['resources'][role]
        cpus = meta['layout']['product' if role=='servers' else role]
        require(isclose(process['user_s']+process['system_s'],process['cpu_s']) and
                isclose(process['cpu_s'],process['usage_s'],abs_tol=2e-6) and
                process['begin_ns']<=t['sent']<t['received']<=process['end_ns'] and
                process['members']==[process['pid']] and not process['churn'] and
                all(w['affinity_before']==w['affinity_after']==sorted(cpus)
                    for w in process['threads']),'local resource accounting')
    require(isclose(r['cpu_us_per_ok'],1e6*r['resources']['servers'][0]['cpu_s']/m['ok'])
            and isclose(t['elapsed']/1e9,m['seconds']) and
            r['origin']['pid']==r['resources']['origin'][0]['pid'],'local CPU cost')
    p, = r['processes']
    s, = r['instances']
    text = s['config']
    require(p['exit_code']==0 and p['control_removed'] and p['sha256']==meta['executable']['A']['sha256']
            and p['pid']==r['resources']['servers'][0]['pid'] and sha(text.encode())==s['sha256']
            and text==local_config(proxy['instances'][0]['config']) and r['targets']==[s['http']]*2,
            'local response config')
    for part,seconds,backend,start,end in [('warmup',1,'warmup_origin',r['initial'][0],s['before']),
                                           ('metrics',3,'upstream',s['before'],s['after'])]:
        m = r[part]
        client(m,'closed',seconds,r['targets'])
        require(m['errors']==m['missed']==r[backend]['calls']==r[backend]['connections']==0
                and end['2xx']-start['2xx']==m['ok'] and end['bytes_total']-start['bytes_total']==1024*m['ok']
                and end['active_requests']==0,'local accounting')


def probe(row,n):
    logs = row['profile']
    require(len(logs)==2 and all(len(v)==len(FIELDS) and all(type(i) is int and i>=0 for i in v)
                                 for v in logs.values()),'worker counters')
    counts = dict(zip(FIELDS,map(sum,zip(*logs.values(),strict=True)),strict=True))
    require(counts['forward']==n and counts['unknown']==0 and all(
        counts[k]>=counts[k+'_8k']>0 for k in ('receive','origin')),'read sites and forwards')
    if row['job']['variant']=='A':
        require(counts['fixed_hop_removals']==20*n and all(counts[k]==n for k in FIELDS[9:]
                if k!='fixed_hop_removals'),'baseline operations')
    return dict(total=counts,per_ok={k:v/n for k,v in counts.items()})


def profile(data,previous):
    cases = {}
    for row in data['rows']:
        mode = row['job']['group']
        n = row['warmup']['ok']+row['metrics']['ok']
        c = cases.setdefault(row['job']['case'],{})
        if mode=='alloc':
            item = summary(row)
            item.update(bytes_8k_share=8192*item['sizes']['8192']/item['requested_bytes'],
                        origin_new=row['warmup_origin']['connections']+row['upstream']['connections'])
        elif mode=='clock':
            item = probe(row,n)
        else:
            item = dict(cpu=row['cpu_us_per_ok'],rps=row['metrics']['rps'],p99=row['metrics']['p99_ms'])
        c[mode] = dict(item,success_including_warmup=n)
    if previous:
        for case,c in cases.items():
            a = previous['cases'][case]
            require(all(c['clock']['total'][k]==0 for k in FIELDS[9:] if k not in
                        ('forward','fixed_hop_removals')) and c['clock']['per_ok']['fixed_hop_removals']<20,
                    'mechanism absent')
            c['allocation_delta'] = {k:c['alloc'][k]-a['alloc'][k] for k in ('alloc_calls','requested_bytes')}
    return dict(next=['smoke' if previous else 'profile-b'],cases=cases)


def audit(data,previous=None):
    phase = data['cfg']['phase']
    rows = data['rows']
    meta = data['meta']
    case = previous.get('isolate_case') if previous else None
    require(data['schema']=='m16' and data['complete'] and 'pending' not in data and 'error' not in data
            and data['cfg']==config(phase,case) and [r['job'] for r in rows]==data['cfg']['jobs']
            and 0<data['elapsed_s']<=data['cfg']['budget_s'],'incomplete, reordered or over budget')
    if phase=='smoke':
        return smoke(data)
    seen = set()
    template = None
    for r in rows:
        j = r['job']
        if j['group']=='local':
            local(r,meta,rows[1])
        else:
            check_row(r,meta)
        pids = {p['pid'] for role in ['servers','origin','client'] for p in r['resources'][role]}
        require(not seen.intersection(pids),'reused process')
        seen.update(pids)
        if r['processes'] and j['group']!='local':
            cfg = tomllib.loads(r['instances'][0]['config'])
            cfg['upstream']['api'].pop('targets')
            require(template is None or template==cfg,'different configuration')
            template = cfg
        if j['group'] in ('primary','isolate','follow'):
            for role,n in [('origin',2),('client',4)]:
                require(r['resources'][role][0]['cpu_s']<.95*n*r['metrics']['seconds'],'saturation '+role)
    if phase.startswith('profile'):
        return profile(data,previous)
    checks = paired(data,'C') if phase=='isolate' else None
    performance = evaluate([r for r in rows if r['job']['group']==phase],phase,case)
    require(performance['valid'],performance.get('error','invalid scores'))
    headroom = {}
    if phase=='primary':
        for r in rows[:2]:
            width = r['job']['case']
            headroom[width] = r['metrics']['rps']/max(x['metrics']['rps'] for x in rows[2:]
                                                      if x['job']['case']==width)
        require(min(headroom.values())>1,'no direct headroom')
    next_steps = ['follow' if performance['passed'] else 'isolate'] if phase=='primary' else []
    return dict(next=next_steps,performance=performance,direct_over_peak=headroom,
                isolate_case=performance['isolate_case'],checks=checks,
                eligible_for_review=phase=='follow' and performance['passed'])


def replay(path):
    data = json.loads(path.read_text())
    phase = data['cfg']['phase']
    plan = path.with_name(phase+'-plan.json')
    dry = json.loads(plan.read_text())
    meta = data['meta']
    require(path.name==phase+'.json' and digest(plan)==data['dry_run'] and dry['cfg']==data['cfg']
            and dry['rules']==RULES and dry['previous']==data['previous'] and dry['layout']==meta['layout']
            and dry['executables']==meta['executable'] and dry['sources']==meta['sources']
            and dry['inputs']==meta['inputs'],'stale plan')
    prev = PREV[phase]
    previous = None
    if prev:
        base = path.with_name(prev+'.json')
        previous = replay(base)
        old = json.loads(base.read_text())['meta']
        names = [base.name,'design.json','candidate.patch']
        if phase=='isolate':
            names.extend(['isolate-design.json','reduced.patch'])
        require(phase in previous['next'] and
                data['previous']=={k:digest(path.with_name(k)) for k in names},'wrong branch or predecessor')
        require(all(old[k]==meta[k] for k in ('layout','production_sha256','git','go','rust',
                'python','openssl','cpu','platform')) and all(all(meta[k][i]==v for i,v in old[k].items()
                if not (k=='inputs' and i=='m16_probe.py' and prev=='profile-a'))
                for k in ('executable','sources','inputs')),'binary or input drift')
        design = json.loads(path.with_name('design.json').read_text())
        require(design['profile_a']==digest(path.with_name('profile-a.json')),'unlinked design')
    else:
        require(not data['previous'],'unexpected predecessor')
    return audit(data,previous)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('file',type=Path)
    args = parser.parse_args()
    print(json.dumps(replay(args.file),indent=2))
