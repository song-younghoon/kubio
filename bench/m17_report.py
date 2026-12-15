"""Offline replay of M17 barriers, observed sockets, service and cost ledgers."""
import argparse
import json
from pathlib import Path

from experiment import digest
from m8_report import require
from m12_audit import resources
from m13_audit import client
from m15_report import identity
from m15_profile import summary as allocations
import m16_report
import m17_drain
import m17_wire
from m17 import PREV, config, delta
from m17_plan import RULES, BODY_HASH, evaluate
from m17_probe import FIELDS


def read(path):
    return json.loads(path.read_text())


def ledger(row, seconds, size):
    w, m = row['warmup'], row['metrics']
    t, events = row['window_ns'], row['origin_events']
    last = 0
    for key in ('initial','warm','before','after'):
        x = events[key]
        require(last < x['begin_ns'] <= x['end_ns'], 'bad origin timestamp')
        last = x['end_ns']
        o = x['stats']
        require(0 <= o['connections'] <= o['calls'] == o['h1'] and
                0 <= o['unused'] <= o['closed'] <= o['accepted'] and
                o['connections'] + o['unused'] <= o['accepted'], 'invalid cumulative counters')
    require(events['before']['end_ns'] <= t['sent'] < t['mid'] < t['received'] <=
            events['after']['begin_ns'], 'origin counters do not bracket window')
    a, b, c, d = [events[k]['stats'] for k in ('initial','warm','before','after')]
    require(a['calls']==a['accepted']==0 and b['calls']==c['calls'],'unexpected traffic')
    layout = []
    for win, duration, start, end, label in ((w,1,a,b,'warmup_origin'), (m,seconds,c,d,'upstream')):
        origin = row[label]
        require(origin == delta(start,end) and all(type(v) is int and v >= 0 for v in origin.values()),
                'new connection denominator')
        require(origin['calls']==origin['h1']==win['ok']>0 and origin['first']<=win['ok']
                and win['errors']==win['timeouts']==win['http_503']==0,'origin retry or error')
        require(win['body_bytes']==size and win['verified_bytes']==size*win['ok'] and
                win['sha256']==BODY_HASH[size] and end['method']=='GET' and
                end['uri']==('/api' if size==1024 else '/api/medium'),'content or path drift')
        layout.append(client(win,row['job']['case'],duration,row['targets']))
    require(layout[0].keys()==layout[1].keys() and m['reused']==m['ok'],'socket replacement')
    require(('-medium' in row['driver_command'])==(size==65536),'wrong body option')
    if row['job']['case']!='rate':
        require(m['missed']==w['missed']==0,'unexpected misses')


def check(row,meta,phase):
    j = row['job']
    size = 65536 if j['case']=='closed' and phase!='follow' else 1024
    ledger(row,2 if phase=='follow' else 3,size)
    resources(row,dict(meta=meta,origin=row['origin']))
    require(row['origin']['info']['cpus']==sorted(meta['layout']['origin']), 'origin affinity')
    if j['variant']=='direct':
        require(not row['processes'] and row['binary']=='rust'
                and row['targets']==[int(row['origin']['addr'].split(':')[1])]*2,'direct origin')
        return
    cfg = identity(row,meta)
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
        require('m17_checkout' not in s['after'],'instrumented score')
        for role,n in [('origin',2),('client',4)]:
            require(row['resources'][role][0]['cpu_s']<.95*n*row['metrics']['seconds'],'saturation '+role)
    cfg['upstream']['api'].pop('targets')
    for key in ('http_listen','https_listen'):
        cfg['server'].pop(key)
    return cfg


def probe(row):
    p = row['profile']
    s, = row['instances']
    n = row['metrics']['ok']
    require(set(p)==set(FIELDS) and all(p[k]==s['after']['m17_'+k]-s['before']['m17_'+k]
            for k in p),'probe delta')
    require(p['checkout']==p['slot']==p['release']==n==p['immediate']+p['handoff']+p['connect_won']
            and p['dial_err']==p['suppressed'] and p['dial_ok']+p['dial_err']==p['dial']
            and p['background']+p['connect_won']==p['dial'],'connector accounting')
    return dict(observed=p, per_success={k:v/n for k,v in p.items() if 'capacity' not in k},
                pool_hit_pct=100*(p['immediate']+p['handoff'])/n,
                dial_started=p['dial']-p['suppressed'],failed=p['dial_err']-p['suppressed'],
                idle_capacity={k:s['after']['m17_'+k] for k in p if 'capacity' in k},
                origin=row['upstream'],ok=n)


def paired(data,target):
    m17_wire.validate(data['wire'])
    for arm,k in zip('AB',('A',target),strict=True):
        require(data['wire'][arm]['sha256']==data['meta']['executable'][k]['sha256'],'wire identity')
    return m16_report.smoke(data) if target=='B' else m16_report.paired(data,target)


def replay(path):
    raw = read(path)
    phase = raw['cfg']['phase']
    meta = raw['meta']
    rows = raw['rows']
    drypath = path.with_name(phase+'-plan.json')
    dry = read(drypath)
    case = raw['cfg'].get('isolated_case')
    cfg = config(phase,case)
    if phase=='diag-a' and raw['previous']:
        partial = path.with_name('diag-a-interrupted.json')
        old = read(partial)
        require(raw['previous']=={partial.name:digest(partial)} and not old['complete']
                and old['elapsed_s']<7 and old['pending']['job']==cfg['jobs'][1]
                and old['rows']==rows[:1] and old['drain']==raw['drain']
                and old['dry_run']==digest(partial.with_name('diag-a-interrupted-plan.json'))
                and all(meta[k]==old['meta'][k] for k in ('executable','sources','layout')),
                'A recovery')
        cfg.update(estimate_s=19,budget_s=23,prior_charged_s=7,remaining_windows=3,checks_s=0,setup_cleanup_s=3)
    require(path.name==phase+'.json' and digest(drypath)==raw['dry_run'] and dry['cfg']==raw['cfg']==cfg
            and dry['rules']==RULES and dry['previous']==raw['previous'] and dry['layout']==meta['layout']
            and dry['executables']==meta['executable'] and dry['sources']==meta['sources']
            and dry['inputs']==meta['inputs'],'plan drift')
    require(raw['schema']=='m17' and raw['complete'] and 'pending' not in raw and 'error' not in raw
            and 0<raw['elapsed_s']<=cfg['budget_s'] and cfg['jobs']==[r['job'] for r in rows],
            'incomplete or over budget')
    prev = PREV[phase]
    if prev:
        base = path.with_name(prev+'.json')
        previous = replay(base)
        old = read(base)['meta']
        names = [base.name,'candidate.patch','design.json']
        if phase=='isolate':
            names.extend(['isolate-design.json','reduced.patch'])
            require(case==read(path.with_name('isolate-design.json'))['case'],'wrong isolation case')
        require(previous['next']==[phase] and
                raw['previous']=={k:digest(path.with_name(k)) for k in names},'branch or links')
        require(all(meta[k]==old[k] for k in ('layout','production_sha256','git','go','rust',
                'python','platform','cpu','openssl')) and all(all(meta[k][i]==v for i,v in old[k].items()
                if not (k=='inputs' and phase=='diag-b' and i in ('m17_probe.py','hyper-1.13.1/src/m17.rs')))
                for k in ('executable','sources','inputs')), 'product or measurement drift')
    if phase=='smoke':
        return paired(raw,'B') | dict(wire_cases=len(m17_wire.CASES))
    processes = set()
    templates = {}
    for row in rows:
        template = check(row,meta,phase)
        key = row['metrics']['body_bytes']
        if template:
            require(template==templates.setdefault(key,template),'config drift')
        pids = {p['pid'] for role in ('servers','origin','client') for p in row['resources'][role]}
        require(not processes.intersection(pids),'recycled process')
        processes.update(pids)
    if phase.startswith('diag'):
        out = {'next':['diag-b' if phase=='diag-a' else 'smoke'],'cases':{}}
        for r in rows:
            j = r['job']
            arm = j['variant']
            result = probe(r) if j['group']=='clock' else allocations(r) | dict(
                    denominator=r['warmup']['ok']+r['metrics']['ok'])
            out['cases'].setdefault(j['case'],{})[j['group']] = result
        require(raw['drain']['sha256']==meta['executable'][arm]['sha256'] and raw['drain_s']<5,
                'drain identity')
        if phase=='diag-b':
            a = read(base)
            p = dry['drain'] | dict(binaries={k:meta['executable'][k]['sha256'] for k in 'AB'})
            out['drain'] = m17_drain.summary(dict(plan=p,A=a['drain'],B=raw['drain'],
                                                  elapsed_s=a['drain_s']+raw['drain_s']))
        return out
    scores = [r for r in rows if r['job']['group']==phase]
    headroom = {}
    if phase=='primary':
        for r in rows[:2]:
            width = r['job']['case']
            headroom[width] = r['metrics']['rps']/max(x['metrics']['rps'] for x in scores
                                                     if x['job']['case']==width)
        require(min(headroom.values())>1,'direct saturation')
    perf = evaluate(scores,phase,case)
    require(perf['valid'],perf.get('error','invalid scores'))
    return dict(performance=perf, direct_over_peak=headroom,
                checks=paired(raw,'C') if phase=='isolate' else None,
                next=['follow' if perf['passed'] else 'isolate'] if phase=='primary' else [],
                eligible_for_review=phase=='follow' and perf['passed'])


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', type=Path)
    print(json.dumps(replay(parser.parse_args().path),indent=2,allow_nan=False))
