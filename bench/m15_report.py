"""Replay the complete predecessor chain. Incomplete or inconsistent evidence cannot pass."""
import argparse
from array import array
from collections import Counter
import json
from pathlib import Path
import tomllib

from experiment import digest
from m8_report import require, parity
from m12_audit import resources
from m13_audit import client
from m14_audit import traffic
from m15 import PREV, TEST_CMDS, config
from m15_equivalence import validate
from m15_plan import RULES, evaluate
from m15_profile import summary
from run import sha


def identity(row,meta):
    j = row['job']
    arm,mode = j['variant'],j['group']
    key = arm+'clock' if mode=='clock' else arm
    proc, = row['processes']
    instance, = row['instances']
    expected = meta['layout']['product']
    require(row['binary']==key and proc['sha256']==meta['executable'][key]['sha256']
            and proc['exit_code']==0 and proc['control_removed'] and proc['info']['cpus']==expected
            and proc['info']['fd_limit']==['4096','4096'], 'product identity')
    lib = {'pc':'profil.so','alloc':'counters.so'}.get(mode)
    if lib:
        require(len(proc['preload'])==1 and proc['preload'][0].endswith('/'+lib),'wrong preload')
    else:
        require(not proc['preload'],'instrumented score')
    require(('profile' in row)==(mode in ('pc','alloc','clock')),'unexpected instrumentation')
    raw = instance['config']
    cfg = tomllib.loads(raw)
    site, = cfg['site']
    server = cfg['server']
    require(sha(raw.encode())==instance['sha256'] and cfg['upstream']==dict(api=dict(
        targets=['http://'+row['origin']['addr']],max_idle=32,max_in_flight=128,max_queue=0,
        connect_timeout_ms=3000,header_timeout_ms=30000,idle_timeout_ms=30000,retries=0))
        and server['limits']==dict(connections=2048,requests=2048,log_buffer=1024)
        and site['host']=='manual.test' and site['route']==[dict(path_prefix='/api',upstream='api')]
        and server["http_listen"]=="127.0.0.1:"+str(instance["http"])
        and server['https_listen']=='127.0.0.1:'+str(instance['tls']),'config drift')
    key = 'tls' if j['case'].startswith('h2') else 'http'
    require(row['targets']==[instance[key]]*2,'wrong target')
    return cfg


def check_row(row,meta):
    j = row['job']
    direct = j['variant']=='direct'
    w,m = row['warmup'],row['metrics']
    resources(row,dict(meta=meta,origin=row['origin']))
    t = row['window_ns']
    require(t['sent']<t['mid']<t['received'] and
            row['origin']['info']['cpus']==sorted(meta['layout']['origin']),'midpoint or origin')
    if j['group']=='follow':
        sockets = [client(x,j['case'],seconds,row['targets']) for x,seconds in [(w,1),(m,3)]]
        require(sockets[0].keys()==sockets[1].keys() and m['reused']==m['ok'],'socket change')
        s, = row['instances']
        for x,origin,before,after in [(w,row['warmup_origin'],row['prewarm'][0],s['before']),
                                      (m,row['upstream'],s['before'],s['after'])]:
            require(origin['calls']==origin['h1']==x['ok'] and after['active_requests']==0
                    and after['2xx']-before['2xx']==x['ok']
                    and after['connections']==x['client_connections'],'follow ledger')
            if j['case'].startswith('h2'):
                require(all(c['peak']==c['concurrency'] for c in x['sockets']),'h2 stream layout')
    else:
        traffic(row,3)
        require(not m['errors'] and not w['errors'],'unexpected primary or diagnostic errors')
    if direct:
        require(row['targets']==[int(row['origin']['addr'].split(':')[1])]*2
                and not row['processes'] and row['binary']=='rust','calibration')
        return
    identity(row,meta)
    proc, = row['processes']
    p, = row['resources']['servers']
    require(proc['pid']==p['pid'] and p['peak_fds']<=4096 and row['throttle_before']==
            row['throttle_after']==[dict(nr_throttled=0,throttled_usec=0)],'scope or throttling')
    for info in [proc['info'],row['origin']['info'],row['client_info']]:
        require(info['limits']['quota_cpus'] is None,'CPU quota')
    if j['group'] in ('primary','follow'):
        for role,n in [('origin',2),('client',4)]:
            require(row['resources'][role][0]['cpu_s']<.95*n*m['seconds'],'saturation '+role)


def pc_summary(r):
    raw = r['profile']
    meta = raw['meta']
    arr = array('H',[0])*((meta['text_size']+1)//2)
    for pc,n,label in raw['bins']:
        offset = pc-meta['text_vma']
        require(0<=offset<meta['text_size'] and offset%2==0 and not arr[offset//2] and
                0<n<65535 and 0<=label<len(raw['labels']),'invalid PC')
        arr[offset//2] = n
    require(sha(arr.tobytes())==raw['pc_sha256'],'raw PC digest')
    s = summary(r)
    groups = Counter()
    for name,n in s['symbols'].items():
        crate = name.lstrip('<& ').split('::')[0].split(' as ')[-1]
        if crate=='kubio':
            group = 'kubio'
        elif crate in ('core','alloc','std','__rustc'):
            group = 'rust'
        elif crate in ('tokio','http','hyper','hyper_util','bytes','httparse','tokio_util',
                       'futures_util','tokio_io_timeout','atomic_waker','mio','arc_swap',
                       'hashbrown','http_body_util','parking_lot_core','socket2','futures_core'):
            group = 'dependency'
        else:
            group = 'unknown'
        groups[group] += n
    return dict(text_samples=s['text_samples'],groups=dict(groups),kernel_samples=None,
                top=list(s['symbols'].items())[:20])


def clock(r):
    threads = r['profile']
    n = r['warmup']['ok']+r['metrics']['ok']
    expected = r['metrics']['client_connections'] if r['job']['variant']=='B' else n
    require(len(threads)==2,'thread clock ledger')
    counts = {}
    for values in threads.values():
        require(set(values)=={'peer_value','request_headers','host','select','route','target_uri',
                              'response_strip'},'missing probe')
        for k,v in values.items():
            require(all(type(c) is int and c>=0 for c in v.values()),'thread clock')
            counts.setdefault(k,Counter()).update(v)
    for k,v in counts.items():
        require(v['calls']==(expected if k=='peer_value' else n),'probe frequency '+k)
        require(abs(v['samples']-v['calls']/64)<2,'probe sampling')
    return {k:dict(v,net_ns=(v['gross_ns']-v['empty_ns'])/v['samples'] if v['samples'] else None)
            for k,v in counts.items()}


def profile(rows,previous):
    result = {}
    for r in rows:
        mode = r['job']['group']
        d = result.setdefault(r['job']['case'],{})
        d[mode] = {'pc':pc_summary,'alloc':summary,'clock':clock}[mode](r)
        d[mode+'_success'] = r['warmup']['ok']+r['metrics']['ok']
    if previous:
        for case,v in result.items():
            a = previous['cases'][case]['alloc']
            b = v['alloc']
            require(b['alloc_calls']<a['alloc_calls'] and b['sizes'].get('9',0)<a['sizes']['9'],
                    'no reduction in allocations')
    return dict(advance=True,cases=result)


def regression(data):
    meta = data['meta']
    validate(data['equivalence'])
    for arm,r in zip('AB',data['protocols'],strict=True):
        require(arm==r['job']['variant'] and
                data['equivalence'][arm]['sha256']==meta['executable'][arm]['sha256'],'smoke binary')
        identity(r,meta)
        parity(dict(job=dict(product='kubio'),parity=r['parity'],tls=r['tls'],
                    configs={0:r['instances'][0]['sha256']}))
    require([t['command'] for t in data['tests']]==TEST_CMDS and
            all(t['code']==0 and t['sha256']==meta['executable']['B']['sha256']
                for t in data['tests']),'product regression')
    return dict(advance=True,requests=len(data['equivalence']['inputs']),tests=len(TEST_CMDS))


def audit(data,previous):
    phase = data['cfg']['phase']
    rows = data['rows']
    meta = data['meta']
    require(data['schema']=='m15' and data['complete'] and 'pending' not in data and 'error' not in data
            and data['cfg']==config(phase) and [r['job'] for r in rows]==data['cfg']['jobs']
            and 0<data['elapsed_s']<=data['cfg']['budget_s'],'incomplete or reordered')
    if phase=='smoke':
        return regression(data)
    seen = set()
    template = None
    for r in rows:
        check_row(r,meta)
        pids = {p['pid'] for role in ['servers','origin','client'] for p in r['resources'][role]}
        require(not seen.intersection(pids),'reused process')
        seen.update(pids)
        if r['processes']:
            cfg = tomllib.loads(r['instances'][0]['config'])
            cfg['upstream']['api'].pop('targets')
            require(template is None or template==cfg,'different config')
            template = cfg
    if phase.startswith('profile'):
        return profile(rows,previous)
    performance = evaluate([r for r in rows if r['job']['group']==phase],phase)
    require(performance['valid'],performance.get('error','scores'))
    headroom = {}
    if phase=='primary':
        for r in rows[:2]:
            case = r['job']['case']
            headroom[case] = r['metrics']['rps']/max(x['metrics']['rps'] for x in rows[2:]
                                                     if x['job']['case']==case)
        require(min(headroom.values())>1,'no direct headroom')
    return dict(advance=performance['passed'] and phase=='primary',performance=performance,
                direct_over_peak=headroom,adopt=phase=='follow' and performance['passed'])


def replay(path):
    data = json.loads(path.read_text())
    phase = data['cfg']['phase']
    plan = path.with_name(phase+'-plan.json')
    dry = json.loads(plan.read_text())
    meta = data['meta']
    require(path.name==phase+'.json' and digest(plan)==data['dry_run'] and dry['cfg']==data['cfg']
            and dry['rules']==RULES and dry['previous']==data['previous'] and dry['layout']==meta['layout']
            and dry['executables']==meta['executable'] and dry['sources']==meta['sources']
            and dry['inputs']==meta['inputs'],'not the planned experiment')
    prev = PREV[phase]
    previous = None
    if prev:
        base = path.with_name(prev+'.json')
        previous = replay(base)
        old = json.loads(base.read_text())['meta']
        require(previous['advance'] and data['previous']=={prev:digest(base),
                **{k:digest(path.with_name(k)) for k in ('hypothesis.json','candidate.patch')}},
                'predecessor gate or digest')
        require(all(old[k]==meta[k] for k in ('layout','production_sha256','git','go','rust',
                'python','openssl','cpu','platform')) and all(all(meta[k][i]==v for i,v in old[k].items()
                if not (k=='inputs' and i=='m15.py' and prev=='profile-a'))
                for k in ('executable','sources','inputs')),'toolchain, hardware or binary drift')
        h = json.loads(path.with_name('hypothesis.json').read_text())
        require(h['profile_a']==digest(path.with_name('profile-a.json')),'unlinked hypothesis')
    else:
        require(not data['previous'],'unexpected predecessor')
    return audit(data,previous)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('file',type=Path)
    args = parser.parse_args()
    print(json.dumps(replay(args.file),indent=2))
