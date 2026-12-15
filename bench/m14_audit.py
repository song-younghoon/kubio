"""Strict evidence checks shared by M14 recording, replay and reporting."""
from collections import Counter
import json
import tomllib

from experiment import digest
from m8 import HERE
from m8_report import parity, require
from m12_audit import resources
from m13_audit import client, identity, linked as linked13
from m14 import PREV, TESTS, config, request
from m14_gate import REASONS, validate
from m14_plan import WIDTH, evaluate
from m14_server import binding
from run import sha


def traffic(row,duration):
    j = row['job']
    w,m = row['warmup'],row['metrics']
    for part,seconds,key in [(w,1,'warmup_origin'),(m,duration,'upstream')]:
        client(part,j['case'],seconds,row['targets'])
        for entry in [part,*part['lanes'],*part['sockets']]:
            require(entry['http_503']==entry['errors']>=0, 'non-admission error')
        require(part['timeouts']==part['missed']==part['planned']==0, 'unexpected failure')
        origin = row[key]
        require(origin['calls']==origin['h1']==part['ok'] and
                0<=origin['connections']<=origin['calls'], 'origin calls or retry')
    def ports(window):
        return {(s['port'],s['client_port']) for s in window['sockets']}
    require(ports(w)==ports(m) and m['reused']==m['ok'], 'socket replacement')
    if j['variant']=='direct':
        return
    # Prewarm is a row-level list in the historical and current schemas.
    for s,z,a,mid in zip(row['instances'],row['initial'],row['prewarm'],row['during'],strict=True):
        b,c = s['before'],s['after']
        require(z['connections']==z['requests_total']==a['requests_total']==0 and
                b['connections']==mid['connections']==c['connections'] and
                b['active_requests']==c['active_requests']==0 and
                0<=mid['active_requests']<=mid['connections'] and
                b['requests_total']<=mid['requests_total']<=c['requests_total'] and
                c['aborted']==c['rejected_total']==0 and c['healthy_targets']==1, 'listener counts')
    require(sum(s['before']['connections'] for s in row['instances'])==m['client_connections'],
            'missing connections')
    for window,start,end in [(w,row['prewarm'],'before'),(m,[s['before'] for s in row['instances']],'after')]:
        for key,field in [('2xx','ok'),('5xx','errors'),('requests_total','started')]:
            counts = [s[end][key]-z[key] for s,z in zip(row['instances'],start,strict=True)]
            require(min(counts)>=0 and sum(counts)==window[field], 'traffic '+key)


def prior_schema():
    path = HERE/'results/m13/follow.json'
    historical = linked13(path)
    for r in historical['rows']:
        traffic(r,historical['cfg']['duration'])
    return dict(sha256=digest(path),checked=len(historical['rows']),
                errors=sum(r['metrics']['errors'] for r in historical['rows']))


def settings(row,port,controlled=False):
    arm = row['job']['variant']
    p, = row['processes']
    n = 1 if arm=='A' else 2
    for key in ('identity','final'):
        binding(p[key],arm,port)
    require(p['exit_code']==0 and p['identity']['sets']==p['final']['sets'] and
            len(row['instances'])==n and len({s['path'] for s in row['instances']})==n and
            len(row['listening'])==2*n and len({ls['inode'] for ls in row['listening']})==2*n,
            'ownership or listener count')
    for key in ('http','tls'):
        require(len({s[key] for s in row['instances']})==(n if controlled else 1), 'ports')
    for i,s in enumerate(row['instances']):
        raw = s['config']
        require(sha(raw.encode())==s['sha256'], 'configuration hash')
        cfg = tomllib.loads(raw)
        up,server = cfg['upstream']['api'],cfg['server']
        require(up==dict(targets=[f'http://127.0.0.1:{port}'],max_idle=32//n,
            max_in_flight=64 if arm=='L' else 128,max_queue=0,connect_timeout_ms=3000,
            header_timeout_ms=650 if controlled else 30000,idle_timeout_ms=30000,retries=0),
            'configuration drift')
        require(server['limits']==dict(connections=2048//n,requests=2048//n,log_buffer=1024//n)
                and cfg['site'][0]['host']=='manual.test' and cfg['site'][0]['route']==[
                    dict(path_prefix='/api',upstream='api')], 'listener budget or mapping')
        owner = p['identity']['sets'][i]
        for proto,key in [('http','http'),('https','tls')]:
            require(server[proto+'_listen']==owner[proto]==f"127.0.0.1:{s[key]}" and
                    owner[proto+'_socket']['reuseport']==(n==2),'listener address or reuse')


def trace(s,proc,final=True):
    trial = proc['identity']['admission']
    arm = trial['arm']
    held = s['held']
    require(len(held)==2 and s['waiters']==0 and 0<=sum(held)<=s['peak']<=128 and
            s['acquired']==sum(s['by_owner']) and s['released']==sum(s['returns']) and
            [a-b for a,b in zip(s['by_owner'],s['returns'],strict=True)]==held and
            all(0<=x<=peak<=s['peak'] for x,peak in zip(held,s['peaks'],strict=True)) and
            (arm!='L' or max(s['peaks'])<=64) and s['binding']['unique_free']==128-sum(held),
            'contradictory slot ledger')
    if final:
        require(held==[0,0] and s['binding']==trial, 'unreturned permit')
    reasons = s['reasons']
    require(set(reasons)==set(REASONS) and min(reasons.values())>=0 and
            sum(s['local_denied'])==reasons['local_full'] and
            all(0<=a<=b for a,b in zip(s['spare_on_denial'],s['local_denied'],strict=True)),
            'reason counts')
    events = s['events']
    require(s['cap']==256 and len(events)==min(256,sum(reasons.values())) and
            len(events)+s['lost']==sum(reasons.values()), 'missing trace events')
    last = -1
    counts = Counter()
    for e in events:
        i = e['listener']
        require(0<=i<len(trial['runtimes']) and e['runtime']==trial['runtimes'][i] and
                e['origin']==trial['origin'] and e['ns']>=last and e['waiters']==0 and
                e['total']==sum(e['held'])<=e['peak']<=s['peak'] and
                all(x<=y for x,y in zip(e['released'],s['returns'],strict=True)), 'failure event')
        last = e['ns']
        counts[e['branch']]+=1
        if e['branch']=='local_full':
            require(arm=='L' and e['held'][i]==64, 'not locally full')
        if e['branch']=='global_full':
            require(arm!='L' and e['total']==128, 'not globally full')
    require(all(n<=reasons[k] for k,n in counts.items()), 'trace category')


def ownership(row,proc):
    # M12/M13 observed the normal client and connector separately. A denied
    # request reached its listener, but had no upstream socket or response.
    d = proc['diag']
    sets = proc['identity']['sets']
    pools = {pool['runtime']:pool for pool in d['pools']}
    require(proc['pid']==d['pid'] and len(pools)==len(d['pools'])==len(sets)==
            len({pool['id'] for pool in d['pools']}), 'pool count')
    for pool in pools.values():
        require(not pool['cross_runtime'] and pool['attempts']>=pool['dials']==len(pool['dial_ports']),
                'dial accounting')
    ports = {k:set(pool['dial_ports']) for k,pool in pools.items()}
    clients = {}
    for m in [row['warmup'],row['metrics']]:
        for c in m['sockets']:
            clients.setdefault(c['client_port'],Counter()).update(ok=c['ok'],started=c['ok']+c['errors'])
    seen = {}
    for p in d['sockets']:
        i = p['index']
        owner = sets[i]
        runtime = owner['runtime']
        c = clients.pop(p['client_port'])
        require(owner['http_socket']['fd']==p['listener_fd'] and p['runtime']==runtime and
                p['listener']==row['targets'][0] and p['pool']==pools[runtime]['id'] and
                seen.setdefault(i,p['state'])==p['state'] and p['peak']==1 and
                not any(p[k] for k in ('cross_runtime','pool_mismatch','active','tls','h2')) and
                p['count']==sum(p['threads'])==sum(p['returned'])==c['started'] and
                c['ok']==p['upstream_requests']==sum(p['upstream_ports'].values()) and
                set(map(int,p['upstream_ports']))<=ports[runtime], 'wrong pool or socket')
    require(not clients and len(set(seen.values()))==len(seen), 'socket or state ownership')


def diagnostics(row):
    p, = row['processes']
    trace(row['mid_slots'],p,False)
    ownership(row,p)
    for s,m,base,end in [(row['warmup_slots'],row['warmup'],row['prewarm'],'before'),
                         (p['slots'],row['metrics'],[a['before'] for a in row['instances']],'after')]:
        trace(s,p)
        reasons = s['reasons']
        require(s['origin_codes']=={'200':m['ok']} and s['acquired']==m['ok'] and
                sum(s['attempts'])==m['started'] and sum(s['admission_503'])==m['errors']==
                reasons['local_full']==sum(reasons.values()) and
                s['local_denied']==s['admission_503']==s['spare_on_denial'], '503 attribution')
        for i,(a,b) in enumerate(zip(row['instances'],base,strict=True)):
            require(s['by_owner'][i]==a[end]['2xx']-b['2xx'] and
                    s['admission_503'][i]==a[end]['5xx']-b['5xx'] and
                    s['attempts'][i]==a[end]['requests_total']-b['requests_total'], 'owner accounting')


def audit_row(r,data):
    meta,cfg = data['meta'],data['cfg']
    j = r['job']
    traffic(r,cfg['duration'])
    resources(r,dict(meta=meta,origin=r['origin']))
    require(r['origin']['info']['cpus']==sorted(meta['layout']['origin']) and
            r['window_ns']['sent']<r['window_ns']['mid']<r['window_ns']['received'],
            'origin placement or window')
    port = int(r['origin']['addr'].split(':')[1])
    if j['group']=='calibration':
        require(not r['processes'] and r['targets']==[port]*2 and r['binary']=='rust'
                and not r['metrics']['errors'] and not r['warmup']['errors'], 'direct calibration')
        return
    settings(r,port)
    # M13 knows the two physical layouts. Admission is verified independently.
    identity(dict(r,job=dict(j,variant='A' if j['variant']=='A' else 'R1')),meta)
    p, = r['processes']
    require(r['targets']==[r['instances'][0]['http']]*2 and all(len(r[key])==1 for key in
            ('established_before','established_after','throttle_before','throttle_after')),
            'target or scope')
    for k in ('throttle_before','throttle_after'):
        require('throttled_usec' in r[k][0], 'missing throttle data')
    if j['group']=='cause':
        require(r['binary']=='diag14','diagnostic build')
        diagnostics(r)
    else:
        require(r['binary']=='score14' and 'diag' not in p and 'slots' not in p and
                'warmup_slots' not in r and 'mid_slots' not in r,'instrumented score')
    if j['variant']!='L':
        require(not r['metrics']['errors'] and not r['warmup']['errors'], 'unexpected A/G error')


def smoke(data):
    gate = data['gate']
    validate(gate)
    require(data['preflight']==prior_schema() and [t['command'] for t in data['tests']]==TESTS
            and all(t['code']==0 for t in data['tests']), 'schema or product regression')
    for v,r in zip('ALG',data['protocols'],strict=True):
        controlled = gate['trials'][v]
        settings(controlled,gate['origin_port'],True)
        p, = controlled['processes']
        trace(p['slots'],p)
        require(sum(p['slots']['attempts'])==p['slots']['acquired']+sum(p['slots']['admission_503'])
                and sum(p['slots']['spare_on_denial'])==(2 if v=='L' else 0),
                'admission or unexpected retry')
        for stage in controlled['boundaries']:
            for key in ('at127','at128','excess','after_release','refilled','empty'):
                trace(stage[key],p,key=='empty')
            if v=='L':
                trace(stage['refusal'],p,False)
        require(r['job']['variant']==v,'protocol layout')
        settings(r,int(r['origin']['addr'].split(':')[1]))
        parity(dict(job={'product':'kubio'},parity=r['parity'],tls=r['tls'],
                    configs={i:s['sha256'] for i,s in enumerate(r['instances'])}))


def decision(data):
    phase = data['cfg']['phase']
    rows = data['rows']
    if phase=='smoke':
        smoke(data)
        return dict(controlled=True,advance=True)
    if phase=='cause':
        total = sum(r['metrics']['errors'] for r in rows)
        return dict(advance=True,local_full=total,verified_spare=sum(
            sum(r['processes'][0]['slots']['spare_on_denial']) for r in rows),
            natural_reproduction=total>0)
    performance = evaluate([r for r in rows if r['job']['group']=='score'])
    require(performance['valid'], 'invalid scores')
    headroom = {k:next(r['metrics']['rps'] for r in rows if r['job']['case']==k and
                    r['job']['group']=='calibration')/max(r['metrics']['rps'] for r in rows
                    if r['job']['case']==k and r['job']['group']=='score') for k in WIDTH}
    return dict(advance=False,performance=performance,direct_over_peak=headroom)


def audit(data):
    phase = data['cfg']['phase']
    rows = data['rows']
    require(data['schema']=='m14' and data['complete'] and 'pending' not in data and
            'error' not in data and data['cfg']==config(phase) and
            [r['job'] for r in rows]==data['cfg']['jobs'] and
            0<data['elapsed_s']<=data['cfg']['budget_s'], 'incomplete, over budget or reordered')
    pids = set()
    for r in rows:
        audit_row(r,data)
        for pid in [r['origin']['pid'],*(p['pid'] for p in r['processes'])]:
            require(pid not in pids, 'reused process')
            pids.add(pid)
    require(data['decision']==decision(data), 'decision mismatch')


def linked(path):
    data = json.loads(path.read_text())
    audit(data)
    phase = data['cfg']['phase']
    dry = path.with_name(phase+'-plan.json')
    require(digest(dry)==data['dry_run'] and json.loads(dry.read_text())==
            request(data['cfg'],data['meta']['layout'],data['previous']), 'dry run mismatch')
    if PREV[phase]:
        source = path.with_name(PREV[phase]+'.json')
        prior = linked(source)
        require(prior['decision']['advance'] and prior['cfg']['phase']==PREV[phase]
                and prior['meta']==data['meta'] and data['previous']==digest(source),
                'predecessor mismatch')
    else:
        require(data['previous'] is None, 'unexpected predecessor')
    return data
