"""Offline M11 evidence. Never count an incomplete window as zero throughput."""
import argparse
import json
from pathlib import Path
from statistics import median

from m8_report import require
from m10_report import measures
from m11_plan import contrasts, delta
from m11_report import audit


def describe(samples):
    result = {}
    for key in ('rps', 'cpu', 'p99'):
        x = [d[key] for d in samples]
        result[key] = dict(min=min(x), median=median(x), max=max(x), positive=sum(n>0 for n in x))
    return result


def pairs(rows, case, left, right):
    selected = [r for r in rows if not r['job']['workers'] and r['job']['case']==case]
    aa, deltas, ordered = None, [], {}
    for a,b in zip(selected[::2],selected[1::2],strict=True):
        order = a['job']['order']
        if order=='AA':
            aa = delta(a,b)
            continue
        require(order in (left+right,right+left),'unexpected pair')
        change = delta(a,b) if order[0]==left else delta(b,a)
        ordered.setdefault(order,[]).append(change)
        deltas.append(change)
    return dict(aa=aa,
                deltas=deltas,summary=describe(deltas) if deltas else None,
                by_order={k:describe(v) for k,v in ordered.items()})


def qualify(closed, rate, misses):
    """Screen to choose the next experiment. Not an inference about significance."""
    if len(closed['deltas'])!=4 or len(rate['deltas'])!=4:
        return dict(sufficient=False,promising=False)
    r = closed['summary']['rps']
    throughput = (r['positive']>=3 and r['median']>=5 and r['median']>abs(closed['aa']['rps'])
                  and all(d['rps']['median']>0 for d in closed['by_order'].values()))
    repeated = [label for label,metric in [('closed_cpu',closed['summary']['cpu']),
                                            ('rate_cpu',rate['summary']['cpu']),
                                            ('rate_p99',rate['summary']['p99'])]
                if metric['positive']>=3]
    return dict(sufficient=True,throughput=throughput,repeated_regressions=repeated,
                repeated_baseline_failure=misses>=2,promising=throughput and not repeated and misses<2)


def sample(row, layout):
    j,m,r = row['job'],row['metrics'],row['resources']
    s = dict(**j,**measures(row),ok=m['ok'],p50=m['p50_ms'],p95=m['p95_ms'],
             timeouts=m['timeouts'],launch=m['launch_p99_ms'],service=m['service_p99_ms'],
             new=row['upstream']['connections'],origin_calls=row['upstream']['calls'],
             established_before=list(map(len,row['established_before'])),
             established_after=list(map(len,row['established_after'])),
             cpu_per_server_s=[p['cpu_s'] for p in r['servers']],
             worker_os=[],busy_pct=row['host']['busy_pct'])
    # Use the actual number of permitted logical CPUs, including SMT.
    for role,key in [('servers','product'),('origin','origin'),('client','client')]:
        s['logical_cpu_pct'][role] = 100*sum(g['cpu_s'] for g in r[role])/m['seconds']/len(layout[key])
    for srv,res in zip(row['instances'],r['servers'],strict=True):
        rec = srv['affinity']
        tids = {t['tid']:t for t in res['threads']}
        for i,tid in enumerate(rec['tids']):
            t = tids[tid]
            s['worker_os'].append(dict(tid=tid,mask=rec['requested'][i],runtime_s=t['runtime_ns']/1e9,
                runqueue_s=t['runqueue_ns']/1e9,migrations=t['migrations'],
                voluntary=t['voluntary_switches'],involuntary=t['involuntary_switches']))
    if j['workers']:
        runtimes = [s['runtime'] for s in row['instances']]
        threads = [w for rt in runtimes for w in rt['workers']]
        entries = sum(w['entered'] for w in threads)
        different = sum(n for rt in runtimes for i,counts in enumerate(rt['transitions'])
                        for k,n in enumerate(counts) if k!=i)
        s['tokio'] = dict(entries=entries,different=different,percent=100*different/entries,
                          by_worker=[w['entered'] for w in threads],
                          **{k:sum(w[k] for w in threads) for k in ('steals','steal_operations','polls')})
    return s


def summary(data):
    audit(data)
    phase = data['cfg']['phase']
    layout = data['meta']['layout']
    rows = data['rows']
    out = dict(phase=phase,elapsed_s=data['elapsed_s'],samples=[sample(r,layout) for r in rows])
    if phase=='primary':
        closed = pairs(rows,'closed','A','B')
        rate = pairs(rows,'rate','A','B')
        missed = sum(s['slo'] is False for s in out['samples'] if s['variant']=='A' and not s['workers'])
        out.update(closed=closed,rate=rate,screen=qualify(closed,rate,missed))
    if phase=='structure':
        out.update(contrasts={k:dict(deltas=v,summary=describe(v)) for k,v in contrasts(rows).items()},
                   rate=pairs(rows,'rate',*data['contrast']),selected=data['contrast'])
    return out


def display(out):
    print(out['phase'],round(out['elapsed_s'],3),'s Preliminary')
    for s in out['samples']:
        print(s['case'],s['order'],s['variant'],'diag' if s['workers'] else 'score',
              '%.0f RPS %.3f us/ok %.3f ms errors %d missed %d' %
              (s['rps'],s['cpu'],s['p99'],s['errors'],s['missed']),
              'worker migrations',[t['migrations'] for t in s['worker_os']])
    for k,v in out.get('contrasts',{}).items():
        print(k,v['summary'])
    for key in ('closed','rate'):
        if key in out:
            print(key,'AA',out[key]['aa'],'paired',out[key]['summary'])
    if 'screen' in out:
        print(out['screen'])


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('path',type=Path)
    p.add_argument('--json',action='store_true')
    a=p.parse_args()
    result=summary(json.loads(a.path.read_text()))
    if a.json:
        print(json.dumps(result,indent=2,allow_nan=False))
    else:
        display(result)
