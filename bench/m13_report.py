"""Audit M13 evidence in order and derive readable per-window and paired results."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
from statistics import median

from m13_audit import linked
from m13_plan import selection
from m13 import follow_result


def spread(seq):
    return dict(median=median(seq),low=min(seq),high=max(seq))


def summarize_row(row):
    m,r,j = row['metrics'],row['resources'],row['job']
    elapsed = m['seconds']
    sets = row['instances']
    counts = [s['before']['connections'] for s in sets]
    ok = [s['after']['2xx']-s['before']['2xx'] for s in sets]
    errors = [s['after']['5xx']-s['before']['5xx'] for s in sets]
    completed = [a+b for a,b in zip(ok,errors)]
    upstream = row['upstream']
    workers,ownership = [],[]
    for p,scope in zip(row['processes'],r['servers'],strict=True):
        by_tid = {thread['tid']:thread for thread in scope['threads']}
        for rt in p['identity']['runtimes']:
            for w in rt['workers']:
                t = by_tid[w['tid']]
                workers.append(dict(pid=p['pid'],runtime=rt['id'],tid=w['tid'],
                                    cpu=t['runtime_ns']/1e9/elapsed,wait_ms=t['runqueue_ns']/1e6,
                                    voluntary=t['voluntary_switches'],involuntary=t['involuntary_switches'],
                                    migrations=t['migrations']))
        if 'diag' in p:
            for s in p['identity']['sets']:
                pool, = [d for d in p['diag']['pools'] if d['runtime']==s['runtime']]
                peers = [t for t in p['diag']['sockets'] if t['index']==s['index'] and t['count']]
                ownership.append(dict(pid=p['pid'],runtime=s['runtime'],pool=pool['id'],
                    actual_ports=len({port for t in peers for port in t['upstream_ports']}),
                    dials=pool['dials'],handler_peaks=[t['peak'] for t in peers],
                    requests=sum(t['count'] for t in peers)))
    throttle = [b.get('throttled_usec',0)-a.get('throttled_usec',0)
                if 'throttled_usec' in a and 'throttled_usec' in b else None
                for a,b in zip(row['throttle_before'],row['throttle_after'],strict=True)]
    t = row['window_ns']
    return dict(**j,planned=m['planned'],started=m['started'],ok=m['ok'],errors=m['errors'],
                timeouts=m['timeouts'],missed=m['missed'],slo=row['slo'],rps=m['rps'],
                p99=m['p99_ms'],launch=m['launch_p99_ms'],service=m['service_p99_ms'],
                cpu=row['cpu_us_per_ok'],cores=row['cores'],**r['peak']['servers'],
                connections=counts,requests=ok,completed=completed,listener_errors=errors,
                warmup_errors=row['warmup']['errors'],completed_pct=100*max(completed)/sum(completed),
                listener_rps=[x/elapsed for x in ok],
                connection_pct=100*max(counts)/sum(counts),request_pct=100*max(ok)/sum(ok),
                active_mid=[s['active_requests'] for s in row['during']],
                client_peaks=[s['peak'] for s in m['sockets']],
                origin_before=[len(s) for s in row['established_before']],
                origin_after=[len(s) for s in row['established_after']],
                new=upstream['connections'],reuse=100*(1-upstream['connections']/upstream['calls']),
                client_cpu=r['client'][0]['cpu_s']/elapsed,origin_cpu=r['origin'][0]['cpu_s']/elapsed,
                process_cpu=[p['cpu_s']/elapsed for p in r['servers']],worker=workers,
                wait_ms=sum(w['wait_ms'] for w in workers),throttled_us=throttle,
                context_switches=sum(w['voluntary']+w['involuntary'] for w in workers),
                cpu_envelope_us=(max(p['end_ns'] for p in r['servers'])
                                -min(p['begin_ns'] for p in r['servers'])-t['elapsed'])/1000,
                ownership=ownership)


def report(path):
    data = linked(path)
    cfg = data['cfg']
    result = dict(phase=cfg['phase'],branch=cfg['branch'],elapsed=data['elapsed_s'],
                  complete=data['complete'],error=data.get('error'))
    rows = data['rows'] if data['complete'] else [data['pending']]
    result['windows'] = windows = [summarize_row(r) for r in rows]
    if cfg['phase']=='smoke':
        return result
    groups = defaultdict(list)
    scores = [w for w in windows if w['group']!='diag']
    for w in scores:
        groups[w['case']+'/'+w['variant']].append(w)
    result['raw_distribution'] = {name:{k:spread([w[k] for w in group]) for k in
        ('rps','cpu','p99','cores','pss_kib','fds','connection_pct','request_pct','wait_ms',
         'origin_cpu','client_cpu','reuse','new','context_switches')} for name,group in groups.items()}
    result['decision'] = (selection([r for r in rows if r['job']['group']=='block'])
                          if cfg['phase']=='primary' else
                          follow_result([r for r in rows if r['job']['group']=='pair'],cfg['branch']))
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input',type=Path)
    parser.add_argument('--json',action='store_true')
    args = parser.parse_args()
    out = report(args.input)
    if args.json:
        print(json.dumps(out,indent=2,allow_nan=False))
    else:
        print(out['phase'], 'complete' if out['complete'] else 'partial, validated evidence only',
              out['error'], round(out['elapsed'],3),'s')
        for w in out['windows']:
            print(w['group'],w['case'],w['block'],w['variant'],round(w['rps']),round(w['cpu'],3),
                  round(w['p99'],3),w['connections'],w['requests'],w['errors'],w['missed'],w['slo'])
        d = out.get('decision',{})
        for k,v in d.get('contrasts',{}).items():
            print(k,{m:round(x,3) for m,x in v['median'].items()},v['joint'])
        if 'branch' in d:
            print('follow branch',d['branch'],'gates',d['gates'],'A/A',d['aa'])
        if 'recommendation' in d:
            print('recommendation',d['recommendation'],d['reasons'])
