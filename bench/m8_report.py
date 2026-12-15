"""Audit M8 rows against the plan independently. No missing sample becomes zero RPS."""
from collections import defaultdict
from math import isclose, isfinite
from statistics import median

from experiment import passed
from plan import check, matrix
from products import PINS
from run import DATA, TYPE, sha
from scope import PRODUCTS, CASES, DEFERRED, support


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def parity(row):
    direct = row['job']['product']=='direct'
    bodies = [DATA, DATA, DATA*1024, b'/api/echo?q=%2F body', b'/api/echo '+4096*b'x',
              b'ok' if direct else None, b'too large\n']
    paths = ['/api','/api/users?x=%2F','/api/big','/api/echo?q=%2F','/api/echo',
             '/healthz' if direct else '/apix','/api/echo']
    for r, target, body in zip(row['parity'],paths,bodies,strict=True):
        status = 404 if body is None else 413 if body == b'too large\n' else 200
        require(r['status']==status and r['path']==target and r['origin_calls']==int(status!=404)
                and r['method']==('POST' if target.startswith('/api/echo') else 'GET'), target)
        if body is not None:
            require(r['bytes']==len(body) and r['sha256']==sha(body) and not r['encoding']
                    and r['mime'].lower()==TYPE and r['length'] in (None,str(len(body))), target)
    if not direct:
        for alpn in ('http/1.1','h2'):
            require(row['tls'][alpn]==dict(tls='TLSv1.3',alpn=alpn,sha256=sha(DATA)), alpn)
        require(row['configs'] and all(len(v)==64 for v in row['configs'].values()), 'missing configs')


def audit(data, partial=False):
    cfg, meta, rows = data['cfg'], data['meta'], data['rows']
    check(cfg)
    order = list(matrix(cfg))
    if not partial:
        require(data.get('complete') and 'pending' not in data, 'unfinished checkpoint')
    require([r['job'] for r in rows]==(order[:len(rows)] if partial else order),
            'missing, duplicate or out-of-order samples')
    require(data['elapsed_s'] <= cfg['time_budget'] and meta['concurrency']==32, 'budget or concurrency')
    for key, pin in PINS.items():
        if key in meta['executable']:
            require(meta['executable'][key]['sha256']==pin['sha256'],key+' binary')
    require(cfg['phase'] in ('origins','compare','trial','sample'), 'unknown phase')
    if cfg['phase']=='trial':
        require(meta['executable']['baseline'] != meta['executable']['kubio'], 'identical builds')
    groups = defaultdict(list)
    for row in rows:
        job = row['job']
        name, case, rate = job['product'], job['case'], job['rate']
        label = f"{name} {case} {job['backend']}/{job['backend_cpus']}"
        require(job['backend'] in meta['executable'] and 'load' in meta['executable'],label)
        if name != 'direct':
            key = 'kubio' if name=='baseline' else name
            require(name in meta['executable'] and set(row['configs'])==meta['templates'][key].keys(),label)
            require(meta['versions'][name]['sha256']==meta['executable'][name]['sha256'],label)
            require(row['product_info']['cpus']==meta['cpu_sets']['product'],label)
        require(row['backend_info']['cpus']==sorted(meta['cpu_sets']['origin'][:job['backend_cpus']]),label)
        if 'client_info' in row:
            require(row['client_info']['cpus']==meta['cpu_sets']['client'],label)
        parity(row)
        if cfg['profile']=='smoke':
            continue
        m, u = row['metrics'], row['upstream']
        require(all(type(m[k]) is int and m[k]>=0 for k in
                    ('errors','timeouts','ok','missed','reused','planned')),label)
        require(m['ok']>=m['reused']>0 and m['errors']>=m['timeouts'],label)
        require(m['seconds']>=cfg['duration'] and isclose(m['rps'],m['ok']/m['seconds'])
                and 0<=m['p50_ms']<=m['p95_ms']<=m['p99_ms'] and isfinite(m['p99_ms']),label)
        require(m['planned']==rate*cfg['duration'] and
                (m['planned']==m['ok']+m['errors']+m['missed'] if rate else not m['missed']),label)
        require(row['slo']==(passed(m,m['planned']) if rate else None),label)
        require(u['calls']==u['h1']>=m['ok'] and 0<=u['connections']<u['calls'],label)
        require(m['protocol']==('HTTP/2.0' if case=='h2' else 'HTTP/1.1')
                and m['alpn']=={'h2':'h2','tls-h1':'http/1.1'}.get(case,'')
                and m['tls_version']==('TLS 1.3' if m['alpn'] else ''),label)
        roles = ['server','client']+(['origin'] if name!='direct' else [])
        for role in roles:
            a = m[role]
            require(a['samples']>0 and not a['churn'] and a['cpu_s']>0 and a['peak_fds']>0
                    and a['peak_rss_kib']>0 and bool(a['cgroup'])==meta['scope'],label+' '+role)
            if meta['scope']:
                require(a['memory_peak_kib']>=a['peak_current_kib']>=a['memory_current_kib']>0,label)
        if meta['scope']:
            require(len({m[role]['cgroup'] for role in roles})==len(roles),label)
        require(m['server']['cpu_s']==m['server_cpu_s'] and
                (name!='nginx' or m['server']['processes']==3),label+' worker accounting')
        if cfg['phase']=='sample':
            require(row['profile']['text_samples']==sum(row['profile']['symbols'].values())>0,label)
        groups[label].append(row)
    return groups


def coverage(data):
    """Report unsupported combinations even if a product failed during startup."""
    cfg = data['cfg']
    pending = data.get('pending', {}).get('job', {})
    completed = [r['job'] for r in data['rows']]
    counts = cfg['repeat'] * len(cfg['backend_cpus'])
    states = {}
    for name in PRODUCTS:
        states[name] = {}
        for case in CASES + DEFERRED:
            status = support(name, case).replace('실행 가능', '환경상 미실행')
            if pending.get('product') == name and pending.get('case') == case:
                status = '검증 실패'
            elif sum(j['product'] == name and j['case'] == case for j in completed) == counts:
                status = '검증 완료'
            states[name][case] = status
    return states


def report(data):
    cfg = data['cfg']
    if not data.get('complete'):
        if cfg['phase'] == 'compare':
            print('부분 비교, 미완료 시료 집계 제외', coverage(data))
        raise ValueError('unfinished checkpoint')
    groups = audit(data)
    print(cfg['profile'], 'Preliminary', len(data['rows']), '시료 검증 완료', round(data['elapsed_s'],2),'s')
    if cfg['phase']=='compare':
        print('4종 비교' if set(cfg['servers'])==set(PRODUCTS) else '부분 비교')
        for name, states in coverage(data).items():
            print(name, states)
    if not groups:
        return
    print('| 제품 조건 원점/CPU | 성공 RPS 중앙값 (범위) | p50/95/99 ms | p99 범위 | CPU µs/성공 | '
          'cgroup 관측 최고 / PSS / RSS KiB | FD | 오류/누락 | SLO |')
    print('|---|---|---|---|---|---|---|---|---|')
    for label,rows in groups.items():
        ms = [r['metrics'] for r in rows]
        rps = [m['rps'] for m in ms]
        tail = [m['p99_ms'] for m in ms]
        latency = '/'.join(f"{median(m[k] for m in ms):.3f}" for k in ('p50_ms','p95_ms','p99_ms'))
        cpu = median(m['server_cpu_s']*1e6/m['ok'] for m in ms)
        def peak(k):
            values = [m['server'][k] for m in ms]
            return '-' if None in values else f'{median(values):.0f}'
        memory = '/'.join(peak(k) for k in ('peak_current_kib','peak_pss_kib','peak_rss_kib'))
        slo = ''.join('P' if r['slo'] else 'F' for r in rows) if rows[0]['job']['rate'] else '-'
        print(f'| {label} | {median(rps):,.0f} ({min(rps):,.0f}~{max(rps):,.0f}) | {latency} | '
              f"{min(tail):.3f}~{max(tail):.3f} | {cpu:.2f} | {memory} | {peak('peak_fds')} | "
              f"{sum(m['errors'] for m in ms)}/{sum(m['missed'] for m in ms)} | {slo} |")

    comparisons(cfg, data['rows'])


def comparisons(cfg, rows):
    if cfg['profile']=='smoke' or cfg['phase']!='compare':
        return
    for n in cfg['backend_cpus']:
        for case in cfg['cases']:
            groups = defaultdict(list)
            for r in rows:
                j = r['job']
                if j['case']==case and j['backend_cpus']==n:
                    groups[j['product']].append(r['metrics'])
            def value(name, metric):
                return median(metric(m) for m in groups[name])
            def rps(m):
                return m['rps']
            peers = [name for name in groups if name not in ('kubio','direct')]
            if case=='a1':
                headroom = value('direct',rps) / max(value(name,rps) for name in cfg['servers'])
                print(f"원점 {n} CPU, 직결 / 최고 프록시 중앙값 {headroom:.3f}배")
            if 'kubio' not in groups or not peers:
                continue
            for name in peers:
                fields = dict(p99=lambda m:m['p99_ms'], cpu=lambda m:m['server_cpu_s']/m['ok'],
                              pss=lambda m:m['server']['peak_pss_kib'],
                              cgroup=lambda m:m['server']['peak_current_kib']) if case=='rate' else dict(rps=rps)
                ratios = [f'{key} {value("kubio",fn)/value(name,fn):.3f}' for key,fn in fields.items()
                          if all(fn(m) for product in (name,'kubio') for m in groups[product])]
                print(case, n, f'Kubio/{name}',*ratios)
    print('단기 관측 비율만 표시한다. 고정 도착률 한 점으로 최대 지속 처리량을 산정하지 않는다.')
