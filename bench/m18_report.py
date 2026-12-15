"""Replay linked M18 inputs, process costs, protocol ledgers and decision rules."""
import argparse
import json
from pathlib import Path

from experiment import digest
from m8_report import require
from m12_audit import resources
from m15_report import identity
import m16_report
import m17_drain
import m17_wire
from m17_report import read, ledger
from m18 import PREV, config
from m18_build import FIELDS
from m18_plan import RULES, duration, body_bytes, evaluate


def counters(row):
    trial = row['job']['variant']
    inst, = row['instances']
    out = []
    for start,end,m in ((row['prewarm'][0],inst['before'],row['warmup']),
                        (inst['before'],inst['after'],row['metrics'])):
        c = {k:end['m18_'+k]-start['m18_'+k] for k in FIELDS}
        require(min(c.values())>=0 and c['lookup']==m['ok']==c['immediate']+c['handoff']+c['won']
                and c['dial']==c['won']+c['background']==c['success']+c['failure']
                and c['failure']==c['suppressed'] and c['attempt']==c['success']
                and c['yielded']==(c['dial'] if trial in 'CB' else 0)
                and c['suppressed']<=c['background'], 'counter mismatch')
        out.append(c)
    require(out[1]==row['profile'], 'counter delta')
    return out


def check(row,meta,phase):
    j = row['job']
    size = body_bytes(phase,j['case'])
    ledger(row,duration(phase),size)
    resources(row,dict(meta=meta,origin=row['origin']))
    require(row['origin']['info']['cpus']==sorted(meta['layout']['origin']), 'origin affinity')
    if j['variant']=='direct':
        require(not row['processes'] and row['binary']=='rust'
                and row['targets']==[int(row['origin']['addr'].split(':')[1])]*2,'direct origin')
        return
    # In M15's binary identity check "clock" denotes the instrumented build.
    cfg = identity(dict(row,job=dict(j,group='clock')),meta) if phase=='diag' else identity(row,meta)
    require(('/api/medium' in cfg['site'][0]['http_exceptions'])==(size==65536),'endpoint exception')
    s, = row['instances']
    for win,start,end in ((row['warmup'],row['prewarm'][0],s['before']),
                          (row['metrics'],s['before'],s['after'])):
        require(end['active_requests']==end['aborted']==end['rejected_total']==0
                and end['connections']==win['client_connections'] and end['healthy_targets']==1
                and end['2xx']-start['2xx']==end['requests_total']-start['requests_total']==win['ok']
                and end['bytes_total']-start['bytes_total']==win['verified_bytes'],'server ledger')
    proc, = row['processes']
    item, = row['resources']['servers']
    require(proc['pid']==item['pid'] and item['peak_fds']<=4096 and row['throttle_before']==
            row['throttle_after']==[dict(nr_throttled=0,throttled_usec=0)], 'resource budget')
    for info in (proc['info'],row['origin']['info'],row['client_info']):
        require(info['limits']['quota_cpus'] is None, 'CPU quota')
    if j['group'] in ('primary','follow','isolate'):
        require(not any(k.startswith(('m17_', 'm18_')) for k in s['after']),'instrumented score')
        for role,n in [('origin',2),('client',4)]:
            require(row['resources'][role][0]['cpu_s']<.95*n*row['metrics']['seconds'],'saturation '+role)
    cfg['upstream']['api'].pop('targets')
    for key in ('http_listen','https_listen'):
        cfg['server'].pop(key)
    return cfg


def paired(raw,arm):
    m17_wire.validate(raw['wire'])
    meta = raw['meta']
    for label,key in zip('AB',('A',arm),strict=True):
        require(raw['wire'][label]['sha256']==meta['executable'][key]['sha256'],'wire binary')
    if arm=='Y':
        return m16_report.paired(raw,arm)
    import m18_mux
    require(raw['fixture_arms']==dict(A='A',B='X'),'legacy fixture aliases')
    m18_mux.validate(raw['mux'])
    for label,key in zip('AB','AX',strict=True):
        h = meta['executable'][key]['sha256']
        require(raw['mux'][key]['sha256']==raw['drain']['plan']['binaries'][label]==h,'L1 binary')
    # Adapt the second label only for the old two-arm validator.
    adapted = dict(raw,meta=dict(meta,executable=dict(meta['executable'],B=meta['executable']['X'])))
    return m16_report.smoke(adapted) | dict(drain=m17_drain.summary(raw['drain']), mux=['h2','h3'])


def replay(path):
    raw = read(path)
    phase = raw['cfg']['phase']
    meta = raw['meta']
    rows = raw['rows']
    drypath = path.with_name(phase+'-plan.json')
    dry = read(drypath)
    case = raw['cfg'].get('isolated_case')
    cfg = config(phase,case)
    require(path.name==phase+'.json' and digest(drypath)==raw['dry_run'] and dry['cfg']==raw['cfg']==cfg
            and dry['rules']==RULES and dry['previous']==raw['previous'] and dry['layout']==meta['layout']
            and dry['executables']==meta['executable'] and dry['sources']==meta['sources']
            and dry['probe_files']==meta['probe_files'] and dry['inputs']==meta['inputs'],'plan drift')
    require(raw['schema']=='m18' and raw['complete'] and 'pending' not in raw and 'error' not in raw
            and 0<raw['elapsed_s']<=cfg['budget_s'] and cfg['jobs']==[r['job'] for r in rows],
            'incomplete or over budget')
    prev = PREV[phase]
    names = ['connect.patch','transfer.patch','connect-on-transfer.patch']
    if prev:
        base = path.with_name(prev+'.json')
        previous = replay(base)
        old = read(base)['meta']
        names.extend([base.name,'candidate.patch','design.json'])
        if phase=='isolate':
            names.extend(['isolate-design.json','reduced.patch'])
            require(case==read(path.with_name('isolate-design.json'))['case'],'wrong isolation case')
        require(previous['next']==[phase], 'wrong branch')
        require(all(meta[k]==old[k] for k in ('layout','production_sha256','git','go','rust',
                'python','platform','cpu','openssl','probe_files')) and
                all(all(meta[k][i]==v for i,v in old[k].items())
                    for k in ('executable','sources','inputs')), 'product or measurement drift')
    require(raw['previous']=={k:digest(path.with_name(k)) for k in names},'evidence links')
    if phase=='smoke':
        require(dry['drain']==raw['drain']['plan'],'return plan')
        return paired(raw,'X')
    processes = set()
    templates = {}
    totals = {}
    for row in rows:
        template = check(row,meta,phase)
        key = row['metrics']['body_bytes']
        if template:
            require(template==templates.setdefault(key,template),'config drift')
        pids = {p['pid'] for role in ('servers','origin','client') for p in row['resources'][role]}
        require(not processes.intersection(pids),'recycled process')
        processes.update(pids)
        if phase=='diag':
            arm = totals.setdefault(row['job']['variant'],{})
            for label,delta in zip(('warm','score'),counters(row),strict=True):
                c = arm.setdefault(label,dict.fromkeys(FIELDS,0))
                for k,v in delta.items():
                    c[k] += v
    scores = [r for r in rows if r['job']['group']==phase]
    headroom = {}
    for r in rows:
        if r['job']['variant']=='direct':
            width = r['job']['case']
            ratio = r['metrics']['rps']/max(x['metrics']['rps'] for x in scores if x['job']['case']==width)
            require(ratio>1,'direct saturation')
            headroom[width] = ratio
    perf = evaluate(scores,phase,case)
    require(perf['valid'],perf.get('error','invalid scores'))
    branch = dict(diag=['smoke'], primary=['follow' if perf['passed'] else 'isolate'])
    return dict(performance=perf,direct_over_peak=headroom,counters=totals,
                checks=paired(raw,'Y') if phase=='isolate' else None,
                next=branch.get(phase,[]),eligible_for_review=phase=='follow' and perf['passed'])


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', type=Path)
    print(json.dumps(replay(parser.parse_args().path),indent=2,allow_nan=False))
