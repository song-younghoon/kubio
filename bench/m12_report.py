"""Reproduce paired effects and resource summaries from the full M12 raw files."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
from statistics import median

from experiment import digest
from m8_report import require
from m12_audit import audit
from m12_plan import change, decision, effects


def distribution(values):
    return dict(median=median(values), low=min(values), high=max(values))


def comparison(changes):
    return {k:dict(**distribution([d[k] for d in changes]),
                   **({} if k=='cores' else dict(improved=sum((d[k]>0 if k in ('rps','efficiency')
                                                                else d[k]<0) for d in changes))))
            for k in changes[0]}


def snapshot(row):
    m,r,j,u = row['metrics'],row['resources'],row['job'],row['upstream']
    seconds = m['seconds']
    def cpu(group):
        return sum(p['cpu_s'] for p in r[group])/seconds

    workers,diag = [],[]
    for proc,res in zip(row['processes'],r['servers']):
        threads = {t['tid']:t for t in res['threads']}
        for rt in proc['identity']['runtimes']:
            for w in rt['workers']:
                t = threads[w['tid']]
                workers.append(dict(pid=proc['pid'],runtime=rt['id'],tid=w['tid'],
                                    cores=t['runtime_ns']/1e9/seconds, wait_s=t['runqueue_ns']/1e9,
                                    migrations=t['migrations'],voluntary=t['voluntary_switches'],
                                    involuntary=t['involuntary_switches']))
        if 'diag' in proc:
            for pool in proc['diag']['pools']:
                peers = [s for s in proc['diag']['sockets'] if s['pool']==pool['id'] and s['count']]
                count = sum(s['count'] for s in peers)
                changes = sum(s['count']-sum(r[i] for i,r in enumerate(s['transitions'])) for s in peers)
                diag.append(dict(pid=proc['pid'],pool=pool['id'],runtime=pool['runtime'],
                                 state=peers[0]['state'],listener=peers[0]['listener'],
                                 observed_upstreams=len({p for s in peers for p in s['upstream_ports']}),
                                 dialed=pool['dials'],sockets=len(peers),requests=count,
                                 mismatches=changes,mismatch_pct=100*changes/count))
    traffic = [s['after']['requests_total']-s['before']['requests_total'] for s in row['instances']]
    # Pool IDs can be assigned in either order in a single process. Present
    # diagnostics in configuration order, even if the client lanes reverse.
    key = 'tls' if j['case'] in ('tls','h2') else 'http'
    ports = [s[key] for s in row['instances']]
    diag.sort(key=lambda d:ports.index(d['listener']))
    allocation = None
    if any('alloc' in p for p in row['processes']):
        n = sum(d['requests'] for d in diag)
        allocation = {k:sum(p['alloc'][k] for p in row['processes'])/n
                      for k in ('alloc_calls','requested_bytes')}
    # A and S workers may serve either lane. Per-set CPU approximations
    # are available only when one execution worker belongs to each set.
    worker_us = None
    if j['variant'] in ('R','C'):
        worker_us = [w['cores']*seconds*1e6/sum(s['ok'] for s in m['sockets'] if s['port']==port)
                     for w,port in zip(workers,ports,strict=True)]
    return dict(**j, rps=m['rps'],cpu=row['cpu_us_per_ok'],p99=m['p99_ms'],cores=row['cores'],
                errors=m['errors'],missed=m['missed'],slo=row['slo'],ok=m['ok'],
                launch=m['launch_p99_ms'],service=m['service_p99_ms'],
                client=cpu('client'),origin=cpu('origin') if r['origin'] else None,
                **r['peak']['servers'],new=u['connections'],reuse=100*(1-u['connections']/u['calls']),
                live_before=[len(x) for x in row['established_before']],
                live_after=[len(x) for x in row['established_after']],
                traffic=traffic,share_pct=[100*v/sum(traffic) for v in traffic],
                lanes=[l['ok'] for l in m['lanes']],workers=workers,diag=diag,
                worker_us_per_set_ok=worker_us,alloc_per_diag_request=allocation,
                launch_by_lane=[l['launch_p99_ms'] for l in m['lanes']],
                excess_us=(row['window_ns']['external']-row['window_ns']['elapsed'])/1000,
                cpu_envelope_us=(max(p['end_ns'] for p in r['servers'])
                                 -min(p['begin_ns'] for p in r['servers'])-row['window_ns']['elapsed'])/1000)


def summary(data):
    audit(data)
    rows = data['rows']
    result = dict(cfg=data['cfg'], elapsed_s=data['elapsed_s'],windows=[snapshot(r) for r in rows])
    groups = defaultdict(list)
    for w in result['windows']:
        if w['group'] in ('block','pair'):
            groups[w['case']+'/'+w['variant']].append(w)
    result['distribution'] = {k:{metric:distribution([w[metric] for w in windows]) for metric in
        ('rps','cpu','p99','cores','pss_kib','fds','memory_kib','new','origin','client','launch','service')}
        for k,windows in groups.items()}
    phase = data['cfg']['phase']
    if phase=='primary':
        result['selection'] = decision(rows)
        result['paired'] = effects(rows)
        peak = max(w['rps'] for w in result['windows'] if w['group']=='block')
        result['direct_over_peak'] = [w['rps']/peak for w in result['windows'] if w['group']=='headroom']
    if phase=='follow':
        paired = defaultdict(list)
        cases = defaultdict(dict)
        for r in rows:
            j = r['job']
            if j['group']=='pair':
                cases[j['case'],j['block']][j['variant']] = r
        base = 'R' if data['cfg']['branch']=='C' else 'A'
        for (case,i),pair in cases.items():
            other, = set(pair)-{base}
            paired[case].append(change(pair[base],pair[other]))
        result['paired'] = dict(paired)
    if 'paired' in result:
        result['changes'] = {k:comparison(ds) for k,ds in result['paired'].items()}
    return result


def linked(path):
    data = json.loads(path.read_text())
    if data['cfg']['phase']!='smoke':
        name = 'primary' if data['cfg']['phase']=='follow' else 'smoke'
        predecessor = path.with_name(name+'.json')
        require(digest(predecessor)==data['previous'],'wrong predecessor')
        previous = json.loads(predecessor.read_text())
        require(previous['cfg']['phase']==name,'wrong predecessor phase')
        if name=='primary':
            previous = linked(predecessor)
        audit(previous)
        if name=='primary':
            require(decision(previous['rows'])['branch']==data['cfg']['branch'],'branch changed')
        for k in ('git','production_sha256','inputs','layout'):
            require(previous['meta'][k]==data['meta'][k], 'different '+k)
        for k,item in previous['meta']['executable'].items():
            require(data['meta']['executable'][k]==item,'different executable')
    return data


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input',type=Path)
    parser.add_argument('--json',action='store_true')
    args = parser.parse_args()
    out = summary(linked(args.input))
    if args.json:
        print(json.dumps(out,indent=2,allow_nan=False))
    else:
        print(out['cfg']['phase'],round(out['elapsed_s'],3),'s')
        for w in out['windows']:
            print(w['group'],w['case'],w['block'],w['variant'],round(w['rps']),round(w['cpu'],3),
                  round(w['p99'],3),round(w['cores'],3),w['errors'],w['missed'],w['slo'])
        print(out.get('selection',''))
        for k,values in out.get('changes',{}).items():
            print(k,{m:round(v['median'],3) for m,v in values.items()})
