"""Independently audit original M11 windows before calculating any paired effects."""
import argparse
from collections import Counter
import json
from math import isclose
from pathlib import Path
from statistics import median
import tomllib

from experiment import passed
from m8_report import parity, require
from m10_report import client, check_runtime, measures
from m11_affinity import validate
from m11_cpu import usage
from m11_plan import config, contrasts, delta, masks, plan, strongest
from run import sha


def audit_row(row, data):
    meta = data['meta']
    layout = meta['layout']
    j,m,w = row['job'],row['metrics'],row['warmup']
    cpus = layout['product']
    expected = masks(j,cpus)
    servers = row['instances']
    n = len(expected)
    binary = 'diag11' if j['workers'] else 'score11'
    require(row['binary']==binary and binary in meta['executable'],'wrong binary')
    require(len(servers)==n and len({s['http'] for s in servers})==n,'listener count')
    require(row['targets']==[s['http'] for s in servers]*(2//n),'target ports')
    warm = client(w,j,1,row['targets'])
    steady = client(m,j,data['cfg']['duration'],row['targets'])
    require(warm.keys()==steady.keys() and m['reused']==m['ok'],'socket continuity')
    sockets = Counter(warm)+Counter(steady)
    require(row['slo']==(passed(m,m['planned']) if m['planned'] else None),'SLO')
    for src,phase in [(row['warmup_origin'],w),(row['upstream'],m)]:
        require(src['h1']==src['calls'] and phase['ok']<=src['calls']<=phase['ok']+phase['errors']
                and 0<=src['connections']<=src['calls'],'origin accounting')
    r = row['resources']
    window = row['window_ns']
    require(window['received']-window['sent']==window['external']>=window['elapsed']
            and isclose(window['elapsed']/1e9,m['seconds']),'clock or duration')
    host = row['host']
    require(set(host['first'])==set(map(str,layout['allowed'])) and
            usage(host['first'],host['last'])==host['busy_pct'],'per-core utilization')
    require(len(r['servers'])==n and len(r['client'])==len(r['origin'])==1
            and r['origin'][0]['pid']==data['origin']['pid']
            and row['client_info']['cpus']==layout['client'],'roles or origin changed')
    for key in ('established_before','established_after'):
        ports = row[key]
        require(len(ports)==n and all(len(set(p))==len(p) for p in ports),'bad socket snapshot')
    scopes = set()
    for role in ('servers','client','origin'):
        for item in r[role]:
            require(item['cgroup'] not in scopes and item['members']==[item['pid']] and
                    not item['churn'] and item['samples']>1,'accounting scopes')
            scopes.add(item['cgroup'])
            require(item['begin_ns']<=window['sent']<window['received']<=item['end_ns'],
                    'CPU window misses part of load')
            require(item['cpu_s']>0 and isclose(item['cpu_s'],item['user_s']+item['system_s'])
                    and isclose(item['cpu_s'],item['usage_s'],abs_tol=2e-6),'CPU modes')
            if role!='servers':
                require(item['threads'] and all(t['affinity_before']==t['affinity_after']==sorted(layout[role])
                        for t in item['threads']),'load or origin thread affinity')
    cpu = sum(i['user_s']+i['system_s'] for i in r['servers'])
    require(isclose(row['cpu_us_per_ok'],cpu*1e6/m['ok']),'combined CPU')
    for s,target,res in zip(servers,expected,r['servers'],strict=True):
        rec = s['affinity']
        validate(rec,cpus,target)
        require(s['process']['cpus']==cpus and rec['pid']==res['pid'] and rec['scope']==res['cgroup'],
                'wrong process or scope')
        during = [snap for snap in rec['snapshots'] if snap['phase']=='during']
        require(rec['snapshots'][2]['at_ns']<=window['sent'] and
                window['received']<=rec['snapshots'][-1]['at_ns'] and
                any(window['sent']<snap['at_ns']<window['received'] for snap in during),
                'affinity not checked inside window')
        owners = dict(zip(rec['tids'],target,strict=True))
        tids = {t['tid'] for t in res['threads']}
        require(owners.keys()<=tids and len(tids)==len(res['threads']),'unobserved worker')
        for t in res['threads']:
            require(t['affinity_before']==t['affinity_after']==owners.get(t['tid'],cpus),'TID mask')
            if t['tid'] in owners:
                require(t['runtime_ns']>0 and all(t[k] is None or t[k]>=0 for k in
                        ('migrations','voluntary_switches','involuntary_switches')), 'worker counters')
        require(sha(s['config'].encode())==s['sha256'],'server config hash')
        parity(dict(job={'product':'kubio'},parity=s['parity'],tls=s['secure'],configs={'server':s['sha256']}))
        settings = tomllib.loads(s['config'])
        up,lim = settings['upstream']['api'],settings['server']['limits']
        require([up['max_idle']*n,up['max_in_flight']*n,up['max_queue'],up['retries'],
                 lim['connections']*n,lim['requests']*n,lim['log_buffer']*n]==[32,128,0,0,2048,2048,1024]
                and up['targets']==['http://'+data['origin']['addr']],'budget or upstream')
        require(('runtime' in s)==j['workers'],'instrumented score')
        if j['workers']:
            rt = s['runtime']
            require([v['tid'] for v in rt['workers']]==rec['tids'],'counter TID')
            check_runtime(rt,sockets,s['http'],target,res['threads'])
    if j['workers']:
        require(not sockets,'unattributed HTTP traffic')


def audit(data):
    cfg = data['cfg']
    phase,rows = cfg['phase'],data['rows']
    require(data['schema']=='m11' and data['complete'] and 'pending' not in data and 'error' not in data
            and cfg==config(phase) and 0<data['elapsed_s']<=cfg['budget_s'],'incomplete or timeout')
    require([r['job'] for r in rows]==plan(phase,data.get('contrast'),data.get('pairs',4)),
            'missing, duplicate or reordered windows')
    if phase=='smoke':
        f = data['failure_probe']
        require(f['exit_code'] and f['reaped'] and f['directory_removed'],'failed cleanup')
    if phase=='structure':
        require(data['contrast']==strongest(rows),'incorrect rate selection')
    meta = data['meta']
    require(data['origin']['info']['cpus']==sorted(meta['layout']['origin'])
            and meta['executable']['score11']!=meta['executable']['diag11'],'origin or instrumentation')
    configs = {}
    for row in rows:
        audit_row(row,data)
        for i,s in enumerate(row['instances']):
            text = s['config']
            key = (len(row['instances']),i)
            require(text==configs.setdefault(key,text),'configuration drift')
