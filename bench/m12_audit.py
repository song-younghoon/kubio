"""Validate raw records without trusting a printed summary or any process-local ID alone."""
from collections import Counter
from math import isclose
import tomllib

from experiment import passed
from m8_report import parity, require
from m10_report import check_counts
from m10_resources import LIMITS
from m11_cpu import _expand, usage
from m12_plan import plan, config
from run import sha


def client(m, case, seconds, targets):
    h2 = case=='h2'
    proto = {'tls':('HTTP/1.1','http/1.1','TLS 1.3'), 'h2':('HTTP/2.0','h2','TLS 1.3')}
    require((m['protocol'],m['alpn'],m['tls_version'])==proto.get(case,('HTTP/1.1','','')), 'protocol')
    tickets = 12000*seconds if case=='rate' else 0
    count = 4 if h2 else 32
    require(m['client_connections']==len(m['sockets'])==count and
            len(m['lanes'])==(4 if h2 else 2),'client socket count')
    check_counts(m,m['seconds'],tickets)
    require(seconds<=m['seconds']<seconds+4,'elapsed')
    histogram = Counter()
    for i,lane in enumerate(m['lanes']):
        check_counts(lane,m['seconds'],tickets//len(m['lanes']))
        histogram.update(lane['histogram'])
        peers = [s for s in m['sockets'] if s['lane']==i]
        require(lane['port']==targets[i%2] and len(peers)==(1 if h2 else 16) and
                all(s['port']==lane['port'] and s['ok']>0 and 0<s['peak']<=s['concurrency']==32//count
                    for s in peers),'client distribution')
        for k in ('ok','errors','reused'):
            require(lane[k]==sum(s[k] for s in peers),'socket '+k)
    for k in ('ok','errors','missed','reused','timeouts'):
        require(m[k]==sum(l[k] for l in m['lanes']),'lane '+k)
    require(dict(histogram)==m['histogram'],'histogram merge')
    sockets = {(s['port'],s['client_port']):s['ok'] for s in m['sockets']}
    require(len(sockets)==count,'duplicate client socket')
    return sockets


def resources(row,data):
    layout = data['meta']['layout']
    m,r,t = row['metrics'],row['resources'],row['window_ns']
    require(t['received']-t['sent']==t['external']>=t['elapsed']
            and isclose(t['elapsed']/1e9,m['seconds']),'window')
    host = row['host']
    require(set(host['first'])==set(map(str,layout['allowed'])) and
            usage(host['first'],host['last'])==host['busy_pct'],'per-core utilization')
    direct = not row['processes']
    require(len(r['servers'])==max(1,len(row['processes'])) and len(r['client'])==1
            and len(r['origin'])==int(not direct)
            and r['servers' if direct else 'origin'][0]['pid']==data['origin']['pid']
            and row['client_info']['cpus']==layout['client'],'resource roles')
    scopes = set()
    for role,limit in LIMITS.items():
        require(r['peak'][role]['memory_kib']<=limit,'memory limit')
        cpus = layout['origin' if direct else 'product'] if role=='servers' else layout[role]
        for p in r[role]:
            require(p['cgroup'] not in scopes and p['members']==[p['pid']] and not p['churn']
                    and p['samples']>1,'scope identity')
            scopes.add(p['cgroup'])
            require(p['begin_ns']<=t['sent']<t['received']<=p['end_ns'],'disjoint CPU window')
            require(p['cpu_s']>0 and isclose(p['cpu_s'],p['user_s']+p['system_s'])
                    and isclose(p['cpu_s'],p['usage_s'],abs_tol=2e-6),'CPU accounting')
            require(p['threads'] and all(w['affinity_before']==w['affinity_after']==sorted(cpus)
                    for w in p['threads']),'CPU mask')
    cpu = sum(p['cpu_s'] for p in r['servers'])
    require(isclose(row['cores'],cpu/m['seconds']) and isclose(row['cpu_us_per_ok'],cpu*1e6/m['ok'])
            and isclose(m['rps'],row['cores']*1e6/row['cpu_us_per_ok']),'combined CPU')


def identity(proc,v,sets,cpus,res):
    pid = proc['pid']
    n = 2 if v=='R' else 1
    width = 2 if v in ('A','S') else 1
    fd = 2048 if v=='C' else 4096
    require(pid==res['pid'] and proc['exit_code']==0 and proc['info']['cpus']==cpus and
            list(map(int,proc['info']['fd_limit']))==[fd,fd] and res['peak_fds']<=fd,'process budget')
    start,end = proc['identity'],proc['final']
    require(start['sets']==end['sets'] and len(start['sets'])==len(sets),'set change')
    tids = {t['tid'] for t in res['threads'] if t['runtime_ns']>0}
    for snap in (start,end):
        rt = snap['runtimes']
        require(snap['pid']==pid and snap['mode']==v and len(rt)==len({x['id'] for x in rt})==n,
                'runtime identity')
        seen = set()
        for old,x in zip(start['runtimes'],rt,strict=True):
            require(old['workers']==x['workers'] and old['id']==x['id'] and x['num_blocking_threads']>=0
                    and x['num_workers']==len(x['workers'])==width,'worker change')
            for i,w in enumerate(x['workers']):
                require(w['index']==i and w['tid'] in tids-seen and _expand(w['allowed'])==set(cpus),
                        'unobserved, pinned or shared worker')
                seen.add(w['tid'])
        for i,(s,owner) in enumerate(zip(sets,snap['sets'],strict=True)):
            require(owner==dict(index=i, runtime=rt[i%n]['id'],config=s['path']+'/kubio.toml',
                    http=f"127.0.0.1:{s['http']}",https=f"127.0.0.1:{s['tls']}"),'set binding')


def ownership(proc,sets,key,case,sockets):
    diag = proc['diag']
    pools = {p['id']:p for p in diag['pools']}
    require(diag['pid']==proc['pid'] and len(pools)==len(diag['pools'])==len(sets),'pool count')
    require(all(not p['pool_mismatch'] and not p['cross_runtime'] and
                (not p['count'] or p['listener'] in {s[key] for s in sets})
                for p in diag['sockets']),'unexpected listener or runtime')
    ports,states,clients = set(),set(),set()
    for s,owner in zip(sets,proc['identity']['sets'],strict=True):
        peers = [p for p in diag['sockets'] if p['listener']==s[key] and p['count']]
        ids = {(p['state'],p['pool']) for p in peers}
        require(len(ids)==1,'unstable set')
        state,pool = ids.pop()
        require(state not in states and pool not in clients and pool in pools,'shared state or pool')
        states.add(state)
        clients.add(pool)
        p = pools[pool]
        require(p['runtime']==owner['runtime'] and not p['cross_runtime'] and
                p['attempts']>=p['dials']==len(p['dial_ports'])>0 and ports.isdisjoint(p['dial_ports']),
                'connector ownership')
        ports.update(p['dial_ports'])
        n = next(x['num_workers'] for x in proc['identity']['runtimes'] if x['id']==owner['runtime'])
        for peer in peers:
            matrix = peer['transitions']
            require(peer['runtime']==owner['runtime'] and not peer['pool_mismatch']
                    and not peer['cross_runtime'] and peer['h2']==(case=='h2')
                    and peer['tls']==(key=='tls'),'connection ownership')
            require(len(matrix)==n and all(len(r)==n for r in matrix)
                    and list(map(sum,matrix))==peer['threads'] and list(map(sum,zip(*matrix)))==peer['returned'],
                    'worker transitions')
            require(sockets.pop((s[key],peer['client_port']),None)==peer['count']==sum(peer['threads'])
                    ==peer['upstream_requests']==sum(peer['upstream_ports'].values())
                    and set(map(int,peer['upstream_ports']))<=set(p['dial_ports']),'upstream attribution')


def audit_row(row,data):
    j,m,w = row['job'],row['metrics'],row['warmup']
    v,case,diag = j['variant'],j['case'],j['group']=='diag'
    direct = v=='direct'
    instances,procs = row['instances'],row['processes']
    n = 0 if direct else 1 if v=='A' else 2
    count = 0 if direct else 2 if v=='C' else 1
    require(len(instances)==n and len(procs)==count and len({s['http'] for s in instances})==n,
            'process or set count')
    key = 'tls' if case in ('h2','tls') else 'http'
    targets = ([int(data['origin']['addr'].split(':')[1])]*2 if direct else
               [s[key] for s in instances]*(2//n))
    if j['reverse']:
        targets.reverse()
    require(row['targets']==targets,'wrong endpoints')
    binary = 'rust' if direct else 'diag12' if diag else 'score12'
    require(row['binary']==binary and binary in data['meta']['executable'],'wrong binary')
    warm = client(w,case,1,targets)
    steady = client(m,case,data['cfg']['duration'],targets)
    require(warm.keys()==steady.keys() and m['reused']==m['ok'],'downstream continuity')
    require(row['slo']==(passed(m,m['planned']) if m['planned'] else None),'SLO')
    for src,phase in [(row['warmup_origin'],w),(row['upstream'],m)]:
        require(src['h1']==src['calls'] and phase['ok']<=src['calls']<=phase['ok']+phase['errors']
                and 0<=src['connections']<=src['calls'],'origin accounting')
    resources(row,data)
    for name in ('established_before','established_after'):
        require(len(row[name])==count and all(len(set(a))==len(a) for a in row[name]),'upstream snapshot')
    for s in instances:
        require(sha(s['config'].encode())==s['sha256'],'config hash')
        parity(dict(job={'product':'kubio'},parity=s['parity'],tls=s['secure'],configs={'server':s['sha256']}))
        settings = tomllib.loads(s['config'])
        up,lim = settings['upstream']['api'],settings['server']['limits']
        require([up['max_idle']*n,up['max_in_flight']*n,up['max_queue'],up['retries'],
                 lim['connections']*n,lim['requests']*n,lim['log_buffer']*n]==[32,128,0,0,2048,2048,1024]
                and up['targets']==['http://'+data['origin']['addr']],'budget or upstream')
        peers = [x for x in m['sockets'] if x['port']==s[key]]
        a,b = s['before'],s['after']
        require(a['active_requests']==b['active_requests']==0 and
                a['rejected_total']==b['rejected_total'] and a['healthy_targets']==b['healthy_targets']==1,
                'request leak, rejection or unavailable origin')
        require(a['connections']==b['connections']==len(peers) and
                sum(x['ok'] for x in peers)<=b['requests_total']-a['requests_total']
                <=sum(x['ok']+x['errors'] for x in peers),'set traffic')
    sockets = Counter(warm)+Counter(steady)
    for i,proc in enumerate(procs):
        sets = instances[i::count]
        identity(proc,v,sets,data['meta']['layout']['product'],row['resources']['servers'][i])
        require(('diag' in proc)==diag and ('alloc' in proc)==(diag and data['cfg']['branch']=='C'),
                'instrumented score')
        if diag:
            ownership(proc,sets,key,case,sockets)
            if 'alloc' in proc:
                require(proc['alloc']['requested_bytes']>=proc['alloc']['alloc_calls']>0,
                        'missing allocation sample')
    if diag:
        require(not sockets,'unattributed downstream socket')


def audit(data):
    cfg = data['cfg']
    phase,branch = cfg['phase'],cfg['branch']
    require(data['schema']=='m12' and data['complete'] and 'pending' not in data and 'error' not in data
            and cfg==config(phase,branch) and 0<data['elapsed_s']<=cfg['budget_s'],'incomplete or timeout')
    require([r['job'] for r in data['rows']]==plan(phase,branch),'missing, duplicate or reordered windows')
    if phase=='smoke':
        from m12_lifecycle import PREFIX,TAIL
        checks = data['lifecycle']
        for name,modes in [('drain','ASRC'),('bind_failure','SRC')]:
            for v in modes:
                test = checks[name][v]
                require(test['controls_released'] and test['ports_released'] and
                        len(test['sets'])==(1 if v=='A' else 2) and
                        len(test['processes'])==(2 if v=='C' else 1) and
                        all(p['reaped'] for p in test['processes']),'resource leak')
                codes = [p['exit_code'] for p in test['processes']]
                if name=='drain':
                    require(not any(codes) and all(s['recovered'] and s['in_flight']==1 and s['cancel']
                            and s['stream_sha256']==sha(PREFIX+TAIL) and s['stream_bytes']==len(PREFIX+TAIL)
                            for s in test['sets']),'incomplete drain')
                else:
                    require(codes[-1]>0 and not any(codes[:-1]) and
                            str(test['occupied']) in test['error'],'missing bind error')
    meta = data['meta']
    layout = meta['layout']
    cpu_ids = [cpu for role in ('product','client','origin') for cpu in layout[role]]
    physical = {(layout['cores'][str(i)]['physical_package_id'],layout['cores'][str(i)]['core_id'])
                for i in cpu_ids}
    require(len(physical)==6 and len(cpu_ids)==len(set(cpu_ids))==8 and
            all(len(layout[k])==n for k,n in [('product',2),('client',4),('origin',2)])
            and len({layout['siblings'][str(i)] for i in layout['client']})==2,
            'lost physical separation')
    require(data['origin']['info']['cpus']==sorted(meta['layout']['origin']) and
            meta['executable']['score12']!=meta['executable']['diag12'],'origin or instrumentation')
    configs = {}
    for row in data['rows']:
        audit_row(row,data)
        for i,s in enumerate(row['instances']):
            k = (len(row['instances']),i)
            require(s['config']==configs.setdefault(k,s['config']),'configuration drift')
