"""Print a compact CSV for each uninstrumented M16 proxy interval."""
import csv
import json
from pathlib import Path
import sys

from m16_report import replay
from m8_report import require


def samples(path):
    replay(path)
    data = json.loads(path.read_text())
    phase = data['cfg']['phase']
    require(phase in ('primary','follow'),'expected proxy scores')
    controls = set()
    for row in data['rows']:
        j, m, r = row['job'], row['metrics'], row['resources']
        if j['group']!=phase:
            continue
        arm = j['variant']
        if arm=='A' and phase=='primary':
            key = j['case'], j['block']
            arm = 'A2' if key in controls else 'A1'
            controls.add(key)
        p, = r['servers']
        active = [t for t in p['threads'] if t['name']=='tokio-rt-worker' and t['runtime_ns']>10**8]
        u = row['upstream']
        out = dict(case=j['case'],block=j['block'],arm=arm,
                   connections=m['client_connections'],protocol=m['protocol'],alpn=m['alpn'],
                   peak_per_connection=max(c['peak'] for c in m['sockets']),
                   planned=m['planned'],started=m['started'],idle_after=len(row['established_after'][0]),
                   ok=m['ok'],errors=m['errors'],missed=m['missed'],timeouts=m['timeouts'],
                   seconds=m['seconds'],rps=m['rps'],cpu_us=row['cpu_us_per_ok'],
                   user_us=p['user_s']*1e6/m['ok'],system_us=p['system_s']*1e6/m['ok'],
                   p50_ms=m['p50_ms'],p99_ms=m['p99_ms'],worst_upper_ms=max(map(int,m['histogram']))/1e6,
                   origin_calls=u['calls'],new=u['connections'],reuse_pct=100*(1-u['connections']/u['calls']),
                   busy_workers=len(active),worker_runqueue_ms=sum(t['runqueue_ns'] for t in active)/1e6,
                   throttled_us=row['throttle_after'][0]['throttled_usec']-row['throttle_before'][0]['throttled_usec'])
        for role in ('servers','origin','client'):
            out[role+'_cores'] = r[role][0]['cpu_s']/m['seconds']
            for k in ('pss_kib','fds'):
                out[role+'_'+k] = r['peak'][role][k]
        yield {k: round(v,6) if isinstance(v,float) else v for k,v in out.items()}


if __name__=='__main__':
    rows = [r for arg in sys.argv[1:] for r in samples(Path(arg))]
    writer = csv.DictWriter(sys.stdout,rows[0],lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)
