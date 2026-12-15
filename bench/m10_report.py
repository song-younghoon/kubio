"""Recompute percentiles, attribution and placement deltas from the original M10 files."""
import argparse
from collections import Counter
import json
from math import ceil, isclose
from pathlib import Path
import tomllib

from experiment import passed
from m8 import CLIENT, ORIGIN, PROXY
from m8_report import parity, require
from m10 import config, plan
from run import sha


def quantile(hist, fraction):
    rank = ceil(sum(hist.values()) * fraction / 100)
    for ns, n in sorted((int(k),v) for k,v in hist.items()):
        rank -= n
        if rank <= 0:
            return ns/1e6
    raise ValueError('empty histogram')


def check_counts(m, seconds, count):
    require(m['ok'] > 0 and 0 <= m['timeouts'] <= m['errors'] and 0 <= m['reused'] <= m['ok'],
            'invalid responses')
    require(isclose(m['seconds'],seconds) and isclose(m['ok']/seconds,m['rps']), 'RPS denominator')
    require(m['planned']==count and 0<=m['missed'] and
            (m['missed']==count-m['ok']-m['errors'] if count else not m['missed']), 'incorrect tickets')
    require(sum(m['histogram'].values())==m['ok'] and all(n>0 for n in m['histogram'].values()),'hist size')
    for q in (50,95,99):
        require(quantile(m['histogram'],q)==m[f'p{q}_ms'], 'incorrect percentile')


def client(m, job, seconds, targets):
    h2 = job['case']=='h2'
    require((m['protocol'],m['alpn'],m['tls_version']) ==
            (('HTTP/2.0','h2','TLS 1.3') if h2 else ('HTTP/1.1','','')), 'protocol')
    planned = seconds*12000 if job['case']=='rate' else 0
    count = job['connections'] if h2 else 32
    require(m['client_connections']==len(m['sockets'])==count and
            len(m['lanes'])==(count if h2 else 2), 'lane/socket count')
    check_counts(m,m['seconds'],planned)
    require(seconds<=m['seconds']<seconds+4,'duration')
    combined = Counter()
    for i,lane in enumerate(m['lanes']):
        check_counts(lane,m['seconds'],planned//len(m['lanes']))
        combined.update(lane['histogram'])
        peers = [s for s in m['sockets'] if s['lane']==i]
        require(lane['port']==targets[0 if h2 else i] and len(peers)==(1 if h2 else 16) and
                all(s['port']==lane['port'] and s['ok'] and 0<s['peak']<=s['concurrency']==32//count
                    for s in peers), 'client distribution')
        for key in ('ok','errors','reused'):
            require(lane[key]==sum(s[key] for s in peers),'socket '+key)
    for key in ('ok','errors','missed','reused','timeouts'):
        require(m[key]==sum(l[key] for l in m['lanes']), 'lane '+key)
    require(dict(combined)==m['histogram'],'histogram merge')
    sockets={(s['port'],s['client_port']):s['ok'] for s in m['sockets']}
    require(len(sockets)==count, 'duplicate socket')
    return sockets


def check_runtime(runtime, sockets, port, cpus, threads):
    n=runtime['num_workers']
    require(n==len(cpus)==len(runtime['workers']) and
            runtime['num_blocking_threads']>=runtime['num_idle_blocking_threads']>=0,'worker count')
    matrix=runtime['transitions']
    require(len(matrix)==n and all(len(r)==n for r in matrix),'transition matrix')
    for peer in runtime['sockets']:
        require(peer['count']==sockets.pop((port,peer['client_port']),None)
                ==sum(peer['threads'])==sum(peer['returned']),'handler counts')
    for i,w in enumerate(runtime['workers']):
        require(w['tid'] in {t['tid'] for t in threads} and
                w['entered']==sum(matrix[i])==sum(s['threads'][i] for s in runtime['sockets']) and
                w['returned']==sum(r[i] for r in matrix)==sum(s['returned'][i] for s in runtime['sockets']),
                'worker TID or transitions')


def audit_row(row, cfg, addr):
    j,m,w = row['job'],row['metrics'],row['warmup']
    variant = j['variant']
    h2 = j['case']=='h2'
    nginx=variant.startswith('nginx')
    expected = [[p] for p in PROXY] if variant=='B' else [PROXY]
    servers = row['instances']
    require(len(servers)==len(expected), 'instance count')
    endpoints = [s['tls' if h2 else 'http'] for s in servers]
    require(row['targets']==(endpoints*2 if len(endpoints)==1 and not h2 else endpoints),'target ports')
    warm = client(w,j,1,row['targets'])
    steady = client(m,j,cfg['duration'],row['targets'])
    require(steady.keys()==warm.keys() and m['reused']==m['ok'],'connection continuity')
    sockets = Counter(warm)+Counter(steady)
    require(row['slo']==(passed(m,m['planned']) if m['planned'] else None),'SLO')
    for source,stats in ((row['upstream'],m),(row['warmup_origin'],w)):
        require(source['h1']==source['calls'] and 0<=source['connections']<=source['calls'],'origin')
        require((source['calls']==0 if variant=='local' else
                 stats['ok']<=source['calls']<=stats['ok']+stats['errors']),'origin accounting')
    r = row['resources']
    require(len(r['servers'])==len(servers) and len(r['origin'])==int(variant!='local') and
            len(r['client'])==1 and row['client_info']['cpus']==CLIENT, 'role count')
    scopes = set()
    starts, ends = [], []
    for role, cpus in [('servers',expected),('origin',[sorted(ORIGIN)]),('client',[CLIENT])]:
        for item, group in zip(r[role],cpus):
            require(item['cgroup'] not in scopes and item['processes']==(3 if role=='servers' and nginx else 1)
                    and not item['churn'] and item['samples']>1, 'accounting scopes')
            scopes.add(item['cgroup'])
            require(item['cpu_s']>0 and isclose(item['user_s']+item['system_s'],item['cpu_s']),'CPU modes')
            require(isclose(item['cpu_s'], item['usage_s'], abs_tol=2e-6), 'cgroup CPU discrepancy')
            starts.append(item['begin_ns'])
            ends.append(item['end_ns'])
            require(item['threads'] and all(t['affinity_before']==t['affinity_after']==group for t in item['threads']),
                    'thread affinity')
    require(min(ends)-max(starts)>=row['window_ns']['external'] and
            isclose(m['seconds'],row['window_ns']['elapsed']/1e9) and
            row['window_ns']['external']>=row['window_ns']['elapsed'], 'measurement window')
    cpu = sum(i['cpu_s'] for i in r['servers'])
    require(isclose(row['cpu_us_per_ok'],cpu*1e6/m['ok']),'combined CPU')
    for server,cpus,resources in zip(servers,expected,r['servers']):
        text = server['config']
        require(sha(text.encode())==server['sha256'] and server['process']['cpus']==cpus, 'config or affinity')
        if variant != 'local':
            parity(dict(job={'product':variant}, parity=server['parity'], tls=server['secure'],
                        configs={'server':server['sha256']}))
        if nginx:
            require('keepalive '+variant[5:]+';' in text and f'server {addr};' in text and
                    'access_log off;' in text,'NGINX config')
            owners = row['nginx_workers']
            require(len(owners)==2 and sorted(p for v in owners.values() for p in v)==
                    sorted(p for _,p in steady), 'unmapped NGINX socket')
        elif variant!='local':
            settings = tomllib.loads(text)
            up,limits=settings['upstream']['api'],settings['server']['limits']
            n=len(servers)
            require([up['max_idle']*n,up['max_in_flight']*n,up['max_queue'],up['retries'],
                     limits['connections']*n,limits['requests']*n,limits['log_buffer']*n]==
                    [32,128,0,0,2048,2048,1024] and up['targets']==['http://'+addr], 'aggregate limits')
        require(('runtime' in server)==j['workers'], 'diagnostic separation')
        if j['workers']:
            require(all(s['h2']==h2 for s in server['runtime']['sockets']), 'worker protocol')
            check_runtime(server['runtime'], sockets, server['tls' if h2 else 'http'], cpus, resources['threads'])
    if j['workers']:
        require(not sockets,'unobserved client socket')


def audit(data):
    cfg=data['cfg']
    phase=cfg['phase']
    rows=data['rows']
    require(data['complete'] and data['schema']=='m10' and 'pending' not in data
            and cfg==config(phase) and data['elapsed_s']<=cfg['budget_s'],'incomplete or timeout')
    require([row['job'] for row in rows]==plan(phase), 'missing or out of order')
    require(data['origin']['info']['cpus']==sorted(ORIGIN) and data['meta']['scope'],'origin cpus')
    origin=data['origin']['addr']
    for row in rows:
        j=row['job']
        if j['variant'] != 'local':
            require(row['resources']['origin'][0]['pid'] == data['origin']['pid'], 'origin replaced')
        if phase=='pool':
            name='pools-workers' if j['workers'] else 'pools'
            require(row['instances'][0]['pool_count']==(1 if j['variant']=='shared' else 2),'pool count')
            if j['workers']:
                require(min(row['instances'][0]['runtime']['pool_picks'])>0,'unused lane')
        else:
            name='workers' if j['workers'] else 'nginx' if j['variant'].startswith('nginx') else 'kubio'
        require(row['binary']==name and name in data['meta']['executable'],'wrong binary')
        audit_row(row,cfg,origin)


def measures(row):
    m=row['metrics']
    r=row['resources']
    u=row['upstream']
    return dict(rps=m['rps'], cpu=row['cpu_us_per_ok'], p99=m['p99_ms'], errors=m['errors'],
                missed=m['missed'], slo=row['slo'], reuse=100*m['reused']/m['ok'],
                origin_reuse=100*(1-u['connections']/u['calls']) if u['calls'] else None,
                resource_peaks=r['peak']['servers'],
                logical_cpu_pct={role:100*sum(p['cpu_s'] for p in r[role])/m['seconds']/n
                                 for role,n in [('servers',2),('client',4),('origin',2)]},
                ok_per_lane=[l['ok'] for l in m['lanes']])


def compare(data):
    deltas={}
    for case in ('closed','rate'):
        pairs=deltas[case]={}
        for tag in ('AA','AB','BA'):
            a,b=[measures(row) for row in data['rows'] if row['job']['case']==case and row['job']['pair']==tag]
            if tag=='BA':
                a,b=b,a
            pairs[tag]=dict(first=a, second=b, delta_pct={k:100*(b[k]/a[k]-1) for k in ('rps','cpu','p99')})
    gain=deltas['closed']
    noise=abs(gain['AA']['delta_pct']['rps'])
    meets=all(gain[t]['delta_pct']['rps']>=5 and gain[t]['delta_pct']['rps']>noise for t in ('AB','BA'))
    regressed=[k for k in ('cpu','p99') if all(deltas['rate'][t]['delta_pct'][k]>0 for t in ('AB','BA'))]
    return dict(cases=deltas, aa_rps_pct=noise, throughput_gate=meets, repeated_rate_regressions=regressed)


def summarize(data):
    audit(data)
    phase=data['cfg']['phase']
    result=dict(phase=phase, elapsed_s=data['elapsed_s'], samples=[])
    if phase in ('primary','pool'):
        result.update(compare(data))
    for row in data['rows']:
        j,m=row['job'],row['metrics']
        servers=row['resources']['servers']
        sample=dict(**j, **measures(row), origin=row['upstream'], launch_p99=m['launch_p99_ms'],
                    service_p99=m['service_p99_ms'], per_server_cpu_s=[s['cpu_s'] for s in servers])
        sample['os']={k:sum(t[k] for s in servers for t in s['threads'] if t[k] is not None)
                      for k in ('voluntary_switches','involuntary_switches','migrations','slices','runqueue_ns')}
        if j['workers']:
            runtimes=[s['runtime'] for s in row['instances']]
            threads=[w for rt in runtimes for w in rt['workers']]
            matrix=[rt['transitions'] for rt in runtimes]
            sample['runtime']=dict(workers=[rt['num_workers'] for rt in runtimes],
                                   blocking=[rt['num_blocking_threads'] for rt in runtimes],
                                   worker_requests=[w['entered'] for w in threads],
                                   different=sum(n for mat in matrix for i,src in enumerate(mat)
                                                 for k,n in enumerate(src) if i!=k),
                                   pool_picks=runtimes[0].get('pool_picks'),
                                   **{key:sum(w[key] for w in threads)
                                      for key in ('steals','steal_operations','polls','local_schedules')})
        if 'nginx_workers' in row:
            sample['worker_sockets']=[len(ports) for ports in row['nginx_workers'].values()]
            sample['worker_rps']=[sum(s['ok'] for s in m['sockets'] if s['client_port'] in ports)/m['seconds']
                                  for ports in row['nginx_workers'].values()]
        if j['case']=='h2':
            sample['streams']=[s['peak'] for s in m['sockets']]
        result['samples'].append(sample)
    return result


def history(previous, current):
    """Reuse the standard four-product auditor. Keep diagnostic rows out of L3."""
    from m9_history import compare as compare_l3, extract
    before, after = extract(previous), extract(current)
    return dict(m9=before, m10=after, **compare_l3(before, after))


def display(out):
    print(out['phase'], 'Preliminary', round(out['elapsed_s'],3), 's')
    for s in out['samples']:
        print(s['pair'],s['case'],s['variant'],s['connections'],
              'RPS %.1f CPU %.3f p99 %.4f errors %d missed %d'%(
                  s['rps'],s['cpu'],s['p99'],s['errors'],s['missed']))
    for case,pairs in out.get('cases',{}).items():
        for t,entry in pairs.items():
            print(case,t,' '.join(f'{k} {v:+.3f}%' for k,v in entry['delta_pct'].items()))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', type=Path)
    parser.add_argument('--against', type=Path, help='compare two standard L3 files and print JSON')
    parser.add_argument('--json', action='store_true')
    args=parser.parse_args()
    result=history(args.against, args.path) if args.against else summarize(json.loads(args.path.read_text()))
    if args.json or args.against:
        print(json.dumps(result,indent=2,allow_nan=False))
    else:
        display(result)
