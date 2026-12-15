"""Offline and inline checks for M13. Idle listeners and uneven hashes are valid."""
from collections import Counter
import json
import tomllib

from experiment import digest, passed
from m8_report import parity, require
from m10_report import check_counts
from m11_cpu import _expand
from m12_audit import resources
from m12_lifecycle import PREFIX, TAIL
from m13 import TESTS, VARIANTS, config, follow_result
from m13_plan import RULES, selection
from run import sha


def client(m,case,duration,targets):
    h2 = case.startswith('h2')
    count = int(case[-1]) if h2 else 128 if case=='wide' else 32
    width = 32//count if h2 else 1
    n = count if h2 else 2
    protocol = ('HTTP/2.0','h2','TLS 1.3') if h2 else ('HTTP/1.1','','')
    require((m['protocol'],m['alpn'],m['tls_version'])==protocol,'protocol')
    planned = 12000*duration if case=='rate' else 0
    check_counts(m,m['seconds'],planned)
    require(duration<=m['seconds']<duration+4 and m['started']==m['ok']+m['errors'],'window or starts')
    require(len(m['lanes'])==n and m['client_connections']==len(m['sockets'])==count,'sockets')
    hist = Counter()
    for i,lane in enumerate(m['lanes']):
        check_counts(lane,m['seconds'],planned//n)
        require(lane['started']==lane['ok']+lane['errors'],'lane starts')
        hist.update(lane['histogram'])
        peers = [s for s in m['sockets'] if s['lane']==i]
        require(lane['port']==targets[i%2] and len(peers)==count//n and all(
            s['port']==lane['port'] and s['ok']>0 and s['dials']==1 and
            0<s['peak']<=s['concurrency']==width for s in peers),'lane layout or redial')
        for k in ('ok','errors','reused'):
            require(lane[k]==sum(s[k] for s in peers),'socket '+k)
    for k in ('ok','started','errors','missed','reused','timeouts'):
        require(m[k]==sum(l[k] for l in m['lanes']),'lane '+k)
    require(dict(hist)==m['histogram'],'histogram merge')
    sockets = {(s['port'],s['client_port']):s['ok'] for s in m['sockets']}
    require(len(sockets)==count,'duplicate socket')
    return sockets


def identity(row,meta):
    v = row['job']['variant']
    cpus = meta['layout']['product']
    count = 2 if v=='C1' else 1
    n = 2 if v in ('R1','R2') else 1
    width = 2 if v=='A' else 1
    fd = 4096//count
    require(len(row['processes'])==count and len(row['instances'])==n*count,'process count')
    require(len(row['listening'])==2*n*count==len({p['inode'] for p in row['listening']}),'inodes')
    listeners = {p['inode']:p for p in row['listening']}
    for i,(proc,res) in enumerate(zip(row['processes'],row['resources']['servers'],strict=True)):
        pid = proc['pid']
        require(pid==res['pid'] and proc['exit_code']==0 and proc['info']['cpus']==cpus and
                proc['prepared_ns']<=row['start_ns']<row['window_ns']['sent'] and
                list(map(int,proc['info']['fd_limit']))==[fd,fd] and res['peak_fds']<=fd,'process budget')
        start,end = proc['identity'],proc['final']
        for k in ('pid','mode','euid','sets'):
            require(start[k]==end[k],'changed '+k)
        require(start['pid']==pid and start['mode']==v and start['euid']==proc['euid']==meta['euid'],
                'runtime owner')
        rt = start['runtimes']
        require(len(rt)==len({r['id'] for r in rt})==len(start['sets'])==n,'runtime count')
        threads = {t['tid']:t for t in res['threads']}
        seen = set()
        for a,b in zip(rt,end['runtimes'],strict=True):
            require(a['workers']==b['workers'] and a['id']==b['id'] and
                    a['num_workers']==b['num_workers']==len(a['workers'])==width and
                    min(a['num_blocking_threads'],b['num_blocking_threads'])>=0,'execution worker')
            for index,w in enumerate(a['workers']):
                require(w['index']==index and w['tid'] in threads.keys()-seen
                        and _expand(w['allowed'])==set(cpus),'worker or mask')
                seen.add(w['tid'])
        for index,(s,owner) in enumerate(zip(row['instances'][i::count],start['sets'],strict=True)):
            require(owner['index']==index and owner['runtime']==rt[index]['id'] and
                    owner['config']==s['path']+'/kubio.toml','set ownership')
            for proto,key in (('http','http'),('https','tls')):
                sock = owner[proto+'_socket']
                require(owner[proto]==f"127.0.0.1:{s[key]}" and sock['reuseport']==(v in ('R1','C1'))
                        and listeners.pop(sock['inode'],None)==dict(pid=pid,fd=sock['fd'],inode=sock['inode'],
                        euid=meta['euid'],ip='127.0.0.1',port=s[key],state='0A'),'listener mismatch')
    require(not listeners,'orphan listener')


def ownership(row,sockets):
    case = row['job']['case']
    h2 = case.startswith('h2')
    width = 32//int(case[-1]) if h2 else 1
    for i,proc in enumerate(row['processes']):
        sets = row['instances'][i::len(row['processes'])]
        diag = proc['diag']
        pools = {p['runtime']:p for p in diag['pools']}
        require(diag['pid']==proc['pid'] and len(pools)==len(diag['pools'])==len(sets)
                ==len({p['id'] for p in diag['pools']}),'independent pools')
        states = {}
        for peer in diag['sockets']:
            require(0<=peer['index']<len(sets) and peer['cross_runtime']==peer['pool_mismatch']==0
                    and peer['active']==0,'socket state')
            owner = proc['identity']['sets'][peer['index']]
            proto = 'https' if peer['tls'] else 'http'
            require(owner[proto+'_socket']['fd']==peer['listener_fd'] and
                    owner[proto]==f"127.0.0.1:{peer['listener']}" and peer['runtime']==owner['runtime']
                    and states.setdefault(peer['index'],peer['state'])==peer['state'],'accepted on wrong set')
        require(len(states)==len(set(states.values())),'shared state')
        for s,owner in zip(sets,proc['identity']['sets'],strict=True):
            pool = pools[owner['runtime']]
            require(pool['cross_runtime']==0 and pool['attempts']>=pool['dials']==len(pool['dial_ports']),
                    'pool runtime or connector count')
            peers = [p for p in diag['sockets'] if p['index']==owner['index'] and p['count']]
            require(len(peers)==s['before']['connections'] and sum(p['count'] for p in peers)==
                    s['after']['2xx']-row['prewarm'][i+owner['index']*len(row['processes'])]['2xx'],'unattributed connection')
            n = proc['identity']['runtimes'][owner['index']]['num_workers']
            upstream = set(pool['dial_ports'])
            for p in peers:
                require(p['pool']==pool['id'] and p['tls']==p['h2']==h2 and 0<p['peak']<=width,
                        'socket protocol or pool')
                matrix = p['transitions']
                require(len(matrix)==n and all(len(r)==n for r in matrix)
                        and list(map(sum,matrix))==p['threads'] and list(map(sum,zip(*matrix)))==p['returned'],
                        'worker transitions')
                require(sockets.pop((p['listener'],p['client_port']),None)==p['count']==sum(p['threads'])
                        ==p['upstream_requests']==sum(p['upstream_ports'].values())
                        and set(map(int,p['upstream_ports']))<=upstream,'upstream attribution')
    require(not sockets,'unattributed workload')


def check_sets(row,addr):
    j,m = row['job'],row['metrics']
    n = 1 if j['variant']=='A' else 2
    sets = row['instances']
    require(len(sets)==n and len({s['path'] for s in sets})==n,'independent sets')
    for k in ('http','tls'):
        require(len({s[k] for s in sets})==(2 if j['variant']=='R2' else 1),'port layout')
    for s,initial,warm,mid in zip(sets,row['initial'],row['prewarm'],row['during'],strict=True):
        require(sha(s['config'].encode())==s['sha256'],'config hash')
        settings = tomllib.loads(s['config'])
        up,server = settings['upstream']['api'],settings['server']
        lim = server['limits']
        require([up['max_idle']*n,up['max_in_flight']*n,up['max_queue'],up['retries'],
                 lim['connections']*n,lim['requests']*n,lim['log_buffer']*n]==[32,128,0,0,2048,2048,1024]
                and up['targets']==['http://'+addr] and server['http_listen']==f"127.0.0.1:{s['http']}"
                and server['https_listen']==f"127.0.0.1:{s['tls']}",'budget or endpoint')
        a,b = s['before'],s['after']
        require(initial['connections']==initial['requests_total']==0 and
                (j['group']=='diag' or warm['requests_total']==0),'seeded score')
        require(a['connections']==mid['connections']==b['connections']<=lim['connections']
                and 0<=mid['active_requests']<=lim['requests'] and a['active_requests']==b['active_requests']==0
                and a['requests_total']<=mid['requests_total']<=b['requests_total']
                and b['rejected_total']==a['rejected_total']==0 and b['healthy_targets']==1,
                'connection, rejection or request leak')
        s_ok = b['2xx']-a['2xx']
        require(s_ok+b['5xx']-a['5xx']==b['requests_total']-a['requests_total'] and bool(s_ok)==bool(a['connections'])
                and b['aborted']==a['aborted'],'listener accounting')
        if j['variant']=='R2':
            require(s_ok==sum(p['ok'] for p in m['sockets'] if p['port']==s['http']),'port routing')
    require(sum(s['after']['5xx']-s['before']['5xx'] for s in sets)==m['errors'] and
            sum(s['before']['5xx']-p['5xx'] for s,p in zip(sets,row['prewarm']))==row['warmup']['errors'],
            'unmatched upstream failure')
    require(sum(s['before']['connections'] for s in sets)==m['client_connections'] and
            sum(s['after']['2xx']-s['before']['2xx'] for s in sets)==m['ok'] and
            sum(s['before']['2xx']-p['2xx'] for s,p in zip(sets,row['prewarm']))==row['warmup']['ok'],
            'traffic sum')


def audit_row(row,data):
    j,m,w = row['job'],row['metrics'],row['warmup']
    diag = j['group']=='diag'
    key = 'tls' if j['case'].startswith('h2') else 'http'
    targets = ([s[key] for s in row['instances']]*2)[:2]
    if j['reverse']:
        targets.reverse()
    require(row['targets']==targets and row['binary']==('diag13' if diag else 'score13')
            and all(('diag' in p)==diag for p in row['processes']),'destinations or instrumentation')
    warm = client(w,j['case'],1,targets)
    steady = client(m,j['case'],data['cfg']['duration'],targets)
    require(warm.keys()==steady.keys() and m['reused']==m['ok'],'connection discontinuity')
    if data['cfg']['branch']=='distribution' and j['case']=='wide':
        for window in (w,m):
            require(all(l['http_503']==l['errors'] and not l.get('timeouts',0)
                        for l in [window,*window['lanes'],*window['sockets']]),'unexpected diagnostic error')
    else:
        require(m['errors']==w['errors']==0,'wrong response or failure')
    require(row['slo']==(passed(m,m['planned']) if m['planned'] else None),'SLO')
    for src,phase in [(row['warmup_origin'],w),(row['upstream'],m)]:
        require(src['h1']==src['calls']==phase['ok'] and 0<=src['connections']<=src['calls'],'origin')
    t = row['window_ns']
    require(t['sent']<t['mid']<t['received'],'midpoint')
    resources(row,data)
    identity(row,data['meta'])
    check_sets(row,data['origin']['addr'])
    for k in ('before','after'):
        require(len(row['established_'+k])==len(row['throttle_'+k])==len(row['processes']),'scope count')
    if diag and data['cfg']['phase'] in ('smoke','primary'):
        require(len(row['probes'])==len(set(targets)) and all(s['before']['connections']>0
                for s in row['instances']),'listener did not receive traffic')
        for probe in row['probes']:
            parity(dict(job={'product':'kubio'},**probe,configs={'server':row['instances'][0]['sha256']}))
    if diag:
        ownership(row,Counter(warm)+Counter(steady))


def audit(data):
    cfg,rows = data['cfg'],data['rows']
    phase,branch = cfg['phase'],cfg['branch']
    require(data['schema']=='m13' and cfg==config(phase,branch),'schema or plan')
    expected = cfg['jobs']
    # The first unscored A window finished before the old offline checker
    # addressed the wrong prewarm field. Preserve the incomplete L1 label.
    # No missing scored window, missing regression, or runtime failure qualifies.
    if phase=='smoke' and not data['complete']:
        require(data.get('meta',{}).get('inputs',{}).get('m13_audit.py')=='98291d8f2a6f3f0386fc5109bbaea00aa58dc7f2af557695539d673062542026',
                'only the original L1 validator has this known schema error')
        require(data.get('error')=="KeyError('prewarm')" and not rows and
                'finished' in data.get('pending',{}),'partial functional evidence')
        rows = [data['pending']]
        expected = expected[:1]
    else:
        require(data['complete'] and 'pending' not in data and 'error' not in data,'incomplete')
    require(0<data['elapsed_s']<=cfg['budget_s'],'timeout')
    require([r['job'] for r in rows]==expected,'missing, duplicate or reordered window')
    layout = data['meta']['layout']
    ids = [cpu for k in ('product','origin','client') for cpu in layout[k]]
    physical = {(layout['cores'][str(i)]['physical_package_id'],layout['cores'][str(i)]['core_id']) for i in ids}
    require(len(ids)==len(set(ids))==8 and len(physical)==6 and
            len({layout['siblings'][str(i)] for i in layout['client']})==2 and
            data['origin']['info']['cpus']==sorted(layout['origin']) and
            data['meta']['executable']['score13']!=data['meta']['executable']['diag13'],'CPU or build')
    configs = {}
    pids = set()
    for row in rows:
        audit_row(row,data)
        for p in row['processes']:
            require(p['pid'] not in pids,'server reused')
            pids.add(p['pid'])
        for s in row['instances']:
            k = len(row['instances']),s['http'],s['tls']
            require(s['config']==configs.setdefault(k,s['config']),'configuration drift')
    if phase=='smoke':
        require([t['command'] for t in data['tests']]==TESTS and all(t['code']==0 for t in data['tests']),
                'regression failed')
        for v in VARIANTS:
            d = data['lifecycle']['drain'][v]
            n = 1 if v=='A' else 2
            require(sum(d['active'])==n*4 and len(d['cancellations'])==n and all(c['recovered'] and
                    c['origin'] in ('eof','reset','broken_pipe') for c in d['cancellations']) and
                    d['released'] and not any(d['codes']) and d['stream_sha256']==sha(PREFIX+TAIL),'drain')
            if v!='A':
                c = data['lifecycle']['collision'][v]
                require(c['codes'][-1]>0 and not any(c['codes'][:-1]) and c['released'] and
                        not c['gate_opened'] and str(c['occupied']) in c['error'],'partial startup')
    else:
        result = (selection([r for r in rows if r['job']['group']=='block']) if phase=='primary'
                  else follow_result([r for r in rows if r['job']['group']=='pair'],branch))
        if branch=='distribution':
            require('PASS' in data['distribution']['test'] and len(data['distribution']['sha256'])==64
                    and result['recommendation'] is None and result['contrasts'].keys()=={'closed','wide'},
                    'diagnostic cannot qualify')
        else:
            require(result['valid'],'invalid decision')
        require(result==data['decision'],'mismatched decision')


def compare_meta(prior,data):
    for k in ('production_sha256','layout','git','executable','euid'):
        require(data['meta'][k]==prior['meta'][k],'changed '+k)
    old,new = prior['meta']['inputs'],data['meta']['inputs']
    changed = {k for k in old.keys() | new.keys() if old.get(k)!=new.get(k)}
    if not prior['complete'] and prior['cfg']['phase']=='smoke':
        require(changed=={'m13.py','m13_audit.py'} and data['cfg']['phase']=='primary' and
                [j['variant'] for j in data['cfg']['jobs'] if j['group']=='diag']==list(VARIANTS[1:]),
                'missing diagnostic coverage or unrelated input change')
    elif data['cfg']['branch']=='distribution' and changed:
        # Historical primary used the strict, score-only recorder. No
        # executable, job, selection rule, or server config may drift.
        require(old['m13.py']=='fec38e2332aa384f29350afc3c49f285b834b5df77049db96dc41808fa1f4971'
                and old['m13_audit.py']=='f34251bba331830d51b403304598cbd36f92a1595622cb5b00521b2be6ff3027'
                and changed=={'m13.py','m13_audit.py'},'unexpected diagnostic change')
    else:
        require(not changed,'input drift')


def linked(path):
    data = json.loads(path.read_text())
    audit(data)
    cfg = data['cfg']
    record = path.with_name(path.stem+'-plan.json')
    request = json.loads(record.read_text())
    require(data['dry_run']==digest(record) and request['cfg']==cfg and request['rules']==RULES
            and request['layout']==data['meta']['layout'] and request['previous']==data['previous'],'dry run')
    if cfg['phase']!='smoke':
        phase = 'primary' if cfg['phase']=='follow' else 'smoke'
        source = path.with_name(phase+'.json')
        require(data['previous']==digest(source),'wrong predecessor hash')
        prior = linked(source)
        require(prior['cfg']['phase']==phase and (phase=='smoke' or prior['decision']['branch']==cfg['branch']),
                'unauthorized branch')
        compare_meta(prior,data)
    return data
