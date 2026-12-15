"""Recompute M14 from raw evidence. Include diagnostics but never rank them."""
import argparse
from collections import Counter
import json
from pathlib import Path
from statistics import median

from m8_report import require
from m13_report import summarize_row
from m14_audit import linked
from m14_plan import WIDTH


def control(data):
    gate = data['gate']
    trials = {}
    for name,r in gate['trials'].items():
        slots = r['processes'][0]['slots']
        trials[name] = dict(stages=[dict(side=b['side'],held127=b['at127']['held'],
            status128=b['response128'],full=b['at128']['held'],status129=b['response129'],
            freed=b['after_release']['held'],replacement=b['replacement'],remaining=b['empty']['held'])
            for b in r['boundaries']], cancellations=len(r['cancellations']),
            reasons=slots['reasons'],peak=slots['peak'],held=slots['held'],acquired=slots['acquired'],
            released=slots['released'],waiters=slots['waiters'],lost=slots['lost'])
    return dict(direct=gate['direct_ok'],origin_entries=gate['origin_entries'],trials=trials,
                tests=[dict(command=t['command'],elapsed=t['elapsed_s'],code=t['code']) for t in data['tests']])


def verify_denials(slots):
    """Cross-check the complete counters against the bounded capture."""
    seen = Counter()
    spare = Counter()
    for e in slots['events']:
        if e['branch']=='local_full':
            i = e['listener']
            require(i in (0,1) and e['held'][i]==64 and 0<=e['held'][1-i]<=64, 'bad local refusal')
            seen[i] += 1
            spare[i] += int(e['held'][1-i]<64)
    for i in range(2):
        require(0<=slots['spare_on_denial'][i]-spare[i]<=
                slots['local_denied'][i]-seen[i]<=slots['lost'], 'unexplained spare capacity')


def summarize(r):
    v = summarize_row(r)
    v.update(p50=r['metrics']['p50_ms'],client_redials=sum(x['dials']-1 for x in r['metrics']['sockets']),
             smt_pct=[r['host']['busy_pct'][str(k)] for k in (6,7)],
             remaining=128-r['processes'][0]['final']['admission']['unique_free'])
    if r['job']['group']=='cause':
        slots = r['processes'][0]['slots']
        verify_denials(slots)
        verify_denials(r['warmup_slots'])
        v.update(mid_held=r['mid_slots']['held'],warmup_peak=r['warmup_slots']['peak'],
                 **{key:slots[key] for key in ('held','peaks','peak','attempts','by_owner','returns',
                     'released','admission_503','waiters','origin_codes','reasons',
                     'spare_on_denial','lost')},recorded=len(slots['events']))
    return v


def describe(values):
    return dict(low=min(values),median=median(values),high=max(values))


def report(path):
    d = linked(path)
    phase = d['cfg']['phase']
    out = dict(phase=phase,elapsed=d['elapsed_s'],complete=d['complete'],decision=d['decision'])
    if phase=='smoke':
        out['control'] = control(d)
        return out
    samples = [r for r in d['rows'] if r['job']['variant']!='direct']
    out['windows'] = windows = [summarize(r) for r in samples]
    out['totals'] = {k:sum(r[k] for r in windows)
                     for k in ('started','ok','errors','missed','timeouts','warmup_errors','client_redials')}
    if phase=='cause':
        events = [e for r in samples for e in r['processes'][0]['slots']['events']
                  if e['branch']=='local_full']
        spare = [64-e['held'][1-e['listener']] for e in events]
        out.update(recorded_spare=describe(spare) if spare else None,
                   recorded_spare_hist=dict(sorted(Counter(map(str,spare)).items())))
    else:
        out['calibration'] = [dict(case=r['job']['case'],rps=r['metrics']['rps'],
                p99=r['metrics']['p99_ms'],ok=r['metrics']['ok'],errors=r['metrics']['errors'],
                origin_cpu=r['cores'],client_cpu=r['resources']['client'][0]['cpu_s']/r['metrics']['seconds'])
                for r in d['rows'] if r['job']['variant']=='direct']
        out['absolute'] = {}
        for k in WIDTH:
            for v in 'AG':
                group = [w for w in windows if w['case']==k and w['variant']==v]
                out['absolute'][k+'/'+v] = {name:describe([r[name] for r in group]) for name in
                    ('rps','cpu','p50','p99','cores','pss_kib','fds','reuse','new','connection_pct',
                     'request_pct','wait_ms','origin_cpu','client_cpu','context_switches')}
    return out


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path',type=Path)
    parser.add_argument('--json',action='store_true')
    args = parser.parse_args()
    d = report(args.path)
    if args.json:
        print(json.dumps(d,indent=2,allow_nan=False))
    elif d['phase']=='smoke':
        for v,r in d['control']['trials'].items():
            print(v,r['stages'],'peak',r['peak'],'released',r['released'],'held',r['held'])
    else:
        for w in d['windows']:
            print(w['block'],w['case'],w['variant'],round(w['rps']),round(w['cpu'],3),
                  round(w['p99'],3),w['connections'],w['listener_errors'],w['remaining'])
        q = d['decision']
        if d['phase']=='cause':
            print(q,'opposite free in recorded events',d['recorded_spare'])
        else:
            perf = q['performance']
            for case,s in perf['cases'].items():
                print(case,'median',s['median'],'joint',s['joint'],'thresholds',s['thresholds'])
            print('performance',perf['passed'],perf['reasons'],'direct/peak',q['direct_over_peak'])
