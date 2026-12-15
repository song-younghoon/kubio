"""One verified M18 proxy window per row, including the two active Tokio threads."""
import csv
from pathlib import Path
import sys

from m8_report import require
from m17_report import read
from m18_build import FIELDS
from m18_report import replay


def workers(row, layout):
    p, = row['resources']['servers']
    # Blocking threads may share the Tokio name. Keep all TIDs in the original JSON.
    threads = sorted((x for x in p['threads'] if x['name']=='tokio-rt-worker'),
                     key=lambda x: -x['runtime_ns'])
    require(len(threads)>=2 and threads[1]['runtime_ns']>10**8 and
            all(t['runtime_ns']<10**8 for t in threads[2:]),'ambiguous active threads')
    m = row['metrics']
    total = sum(t['runqueue_ns'] for t in threads[:2])/1e6
    out = dict(wait_ms=total,wait_ms_10k=10000*total/m['ok'])
    for i,t in enumerate(sorted(threads[:2],key=lambda t:t['tid']),1):
        prefix = f'w{i}_'
        for k in ('tid','cpu_before','cpu_after','voluntary_switches','involuntary_switches','migrations'):
            out[prefix+k] = t[k]
        out[prefix+'run_ms'] = t['runtime_ns']/1e6
        out[prefix+'wait_ms'] = t['runqueue_ns']/1e6
        out[prefix+'wait_pct'] = 100*t['runqueue_ns']/row['window_ns']['elapsed']
        out[prefix+'wait_ms_10k'] = t['runqueue_ns']/(100*m['ok'])
    for cpu in layout['product']:
        for sibling in layout['siblings'][str(cpu)].split(','):
            out['cpu'+sibling+'_busy_pct'] = row['host']['busy_pct'][sibling]
    return out


def samples(path):
    replay(path)
    data = read(path)
    phase = data['cfg']['phase']
    controls = set()
    for row in data['rows']:
        j,m,r = row['job'],row['metrics'],row['resources']
        if j['group']!=phase:
            continue
        arm = j['variant']
        if phase=='primary' and arm=='A':
            k = j['case'],j['block']
            arm = 'A2' if k in controls else 'A1'
            controls.add(k)
        n,b = m['ok'],m['verified_bytes']
        p, = r['servers']
        u = row['upstream']
        out = dict(phase=phase,case=j['case'],block=j['block'],arm=arm,
                   protocol=m['protocol'],alpn=m['alpn'],sockets=m['client_connections'],
                   streams=max(c['peak'] for c in m['sockets']),seconds=m['seconds'],
                   planned=m['planned'],started=m['started'],ok=n,errors=m['errors'],
                   missed=m['missed'],timeouts=m['timeouts'],verified_bytes=b,rps=m['rps'],
                   cpu_us=row['cpu_us_per_ok'],user_us=p['user_s']*1e6/n,system_us=p['system_s']*1e6/n,
                   cpu_ms_gib=p['cpu_s']*1000*2**30/b,mib_s=b/m['seconds']/2**20,
                   p50_ms=m['p50_ms'],p99_ms=m['p99_ms'],calls=u['calls'],new=u['connections'],
                   new_per_10k=10000*u['connections']/n,first=u['first'],closed=u['closed'],
                   unused=u['unused'],reuse_pct=100*(1-u['first']/u['calls']),
                   established_before=len(row['established_before'][0]),
                   established_after=len(row['established_after'][0]),
                   throttled_us=row['throttle_after'][0]['throttled_usec']-row['throttle_before'][0]['throttled_usec'])
        out.update(workers(row,data['meta']['layout']))
        for role in ('servers','origin','client'):
            out[role+'_cores'] = r[role][0]['cpu_s']/m['seconds']
            for k in ('pss_kib','fds'):
                out[role+'_'+k] = r['peak'][role][k]
        for k in FIELDS:
            out['probe_'+k] = row.get('profile',{}).get(k)
        yield {k:round(v,6) if isinstance(v,float) else v for k,v in out.items()}


def write(paths,output):
    rows = [row for path in paths for row in samples(path)]
    writer = csv.DictWriter(output,rows[0],lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)


if __name__=='__main__':
    write(map(Path,sys.argv[1:]),sys.stdout)
