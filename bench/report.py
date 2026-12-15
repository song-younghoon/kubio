"""Validate raw counts, repeated pairs and the complete plan before labelling a run."""
import argparse
from scope import LEGACY
from collections import defaultdict
import json
from math import isclose, isfinite
from pathlib import Path
from statistics import median

from experiment import passed
from run import CASES, EXE_SHA, TYPE, followup, key, matrix, sha, summary


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def expected(data):
    """Reconstruct the adaptive comparison point from primary samples, not the summary."""
    repeat, rows = data['repeats'], data['rows']
    if 'plan' in data:
        cases, rates = data['cases'], data['sweep_rates']
        plan = data['plan']
        require(data.get('complete'), 'unfinished checkpoint')
        require(plan[0] == dict(cases=['proxy'], rate=0, servers=['direct']), 'missing direct run')
        require(len(set(cases)) == len(cases) and cases and set(cases) <= CASES.keys(), 'bad cases')
        require(rates == sorted(set(rates)) and all(r > 0 for r in rates), 'bad sweep rates')
        controlled = [c for c in cases if c in ('static', 'proxy')]
        base = [dict(cases=controlled, rate=r, servers=list(LEGACY)) for r in rates]
        closed = dict(cases=cases, rate=0, servers=list(LEGACY))
        require((plan[1:] == [closed] + base) or
                (rates and controlled and plan[1:] == base), 'plan does not match settings')
        if rates:
            highs, more = followup(rows, cases, rates, repeat)
            require(data.get('slo_rates') == highs and data.get('common_plan') == more,
                    'missing or incorrect common comparison')
            plan = plan + more
    else:
        # Legacy formal.json has no manifest. Its contract was all three closed cases.
        cases = ['fixed','static','proxy'] if repeat >= 5 else list(dict.fromkeys(
            r['case'] for r in rows if r['server'] != 'direct' and not r['rate']))
        plan = [dict(cases=['proxy'], rate=0, servers=['direct']),
                dict(cases=cases, rate=0, servers=list(LEGACY))]
        rates = []
        if data.get('slo_rates'):
            controlled = [c for c in cases if c in ('static','proxy')]
            for r in (5000,10000,20000,40000,80000,160000):
                rates.append(r)
                plan.append(dict(cases=controlled, rate=r, servers=list(LEGACY)))
                if all(any(not x['slo'] for x in rows if key(x)[:3] == (s,c,r))
                       for c in controlled for s in LEGACY):
                    break
            highs, extra = followup(rows, cases, rates, repeat)
            require(highs == data['slo_rates'], 'incorrect historical SLO rates')
            plan += extra
    return list(matrix(plan, repeat)), rates


def verify(data):
    require(data['executable']['caddy']['sha256'] == EXE_SHA, 'unexpected Caddy binary')
    require(data['protocol'] == 'h1 keep-alive' and data['concurrency'] == 32, 'protocol or workers')
    require(len(data['parity']) == 9, 'parity matrix')
    for path, body in CASES.values():
        status, headers, size, digest = data['parity']['GET ' + path]
        require((status, size, digest) == (200,len(body),sha(body)) and headers['Content-Type'] == TYPE,
                f'incorrect representation at {path}')
    rows = data['rows']
    repeat, duration = data['repeats'], data['measurement_s']
    formal = repeat >= 5 and data['warmup_s'] >= 15 and duration >= 60
    require(repeat > 0 and (data.get('tier') != 'formal' or formal), 'insufficient formal run')
    order, rates = expected(data)
    require(list(map(key, rows)) == order, 'missing, duplicate or unordered samples')
    require(data['summary_min_median_max'] == summary(rows), 'summary mismatch')
    groups = defaultdict(list)
    for row in rows:
        label = str(key(row))
        require(all(type(row[k]) is int and row[k] >= 0 for k in
                    ('ok','errors','missed','timeouts','rate','repeat')), label)
        total = row['errors'] + row['ok'] + row['missed']
        require(row['seconds'] >= duration and row['timeouts'] <= row['errors'] and row['ok'] > 0, label)
        require(0 <= row['p50_ms'] <= row['p95_ms'] <= row['p99_ms'] and isfinite(row['p99_ms']),label)
        require(isclose(row['rps'], row['ok']/row['seconds']) and
                isclose(row['cpu_us_per_ok'], row['server_cpu_s']*1e6/row['ok']), label)
        if row['rate']:
            require(total == row['rate'] * duration and row['slo'] == passed(row,total), label)
        else:
            require(not row['slo'] and not row['missed'], label)
        if row['server'] != 'direct':
            groups[key(row)[:3]].append(row)
    return formal, groups, rates


def report(data):
    formal, groups, rates = verify(data)
    print('정식 측정' if formal else '단기 측정', len(data['rows']), '시료 검증 완료')
    print('| 구분 | 서버 | 예정/s | 통과/반복 | 성공 RPS 중앙값 (범위) | p50 / p95 / p99 ms | CPU µs/성공 | 최고 RSS KiB | 오류 / 누락 합계 |')
    print('|---|---|---:|---:|---:|---:|---:|---:|---:|')
    for (server,case,rate), samples in sorted(groups.items()):
        def med(k):
            return median(r[k] for r in samples)
        throughput = [r['rps'] for r in samples]
        elapsed = ' / '.join(f'{med(k):.3f}' for k in ('p50_ms','p95_ms','p99_ms'))
        errors, missed = (sum(r[k] for r in samples) for k in ['errors','missed'])
        passes = sum(r['slo'] for r in samples) if rate else '–'
        print(f"| {case} | {server} | {rate or '–'} | {passes}/{len(samples)} | "
              f"{median(throughput):,.0f} ({min(throughput):,.0f}~{max(throughput):,.0f})"
              f" | {elapsed} | {med('cpu_us_per_ok'):.2f} | {med('peak_rss_kib'):,.0f} | {errors} / {missed} |")
    for case in data.get('slo_rates', {}):
        for name in LEGACY:
            high = data['slo_rates'][case][name]
            failed = [r for r in rates if not all(s['slo'] for s in groups[name,case,r])]
            print(case, name, '최고 통과', high or '없음', '최초 실패', min(failed, default='없음'),
                  '통과 이후 실패', min((r for r in failed if r>high), default='미확인'),
                  '비단조 결과, 전송 지연과 재현성 확인 필요' if failed and failed[0] < high else '')
        print(case, '공통 80%', min(data['slo_rates'][case].values()) * 4 // 5 or '미산출')


def combined(runs):
    """Combine disjoint, verified primary steps. Keep supplemental repeats separate."""
    first = runs[0]
    primary, extras = {}, defaultdict(list)
    for data in runs:
        formal, groups, rates = verify(data)
        require(formal and rates and 'plan' in data, 'only completed formal sweeps may be combined')
        for field in ('platform','cpu','affinity','fd_limit','inputs','executable','protocol',
                      'warmup_s','measurement_s','concurrency','repeats','production_sha256',
                      'max_rss_kib','go','rust','cgroup_limits'):
            require(data[field] == first[field], f'different {field}')
        for group, rows in groups.items():
            if group[2] in rates:
                require(group not in primary, f'duplicate primary series {group}')
                primary[group] = rows
            elif group[2]:
                extras[group].append(rows)
    for case in sorted({k[1] for k in primary}):
        rates = sorted({r for s,c,r in primary if c == case})
        highs = []
        for name in LEGACY:
            series = {r:primary[name,case,r] for r in rates}
            failed = [r for r in rates if not all(x['slo'] for x in series[r])]
            high = max((r for r in rates if r not in failed), default=0)
            highs.append(high)
            print(case, name, '최고 통과', high or '없음', '최초 실패', min(failed,default='미확인'),
                  '다음 실패', min((r for r in failed if r>high),default='미확인'))
            for r, rows in series.items():
                print(' ', r, f"{sum(x['slo'] for x in rows)}/{len(rows)}",
                      'p99', [round(x['p99_ms'],3) for x in rows],
                      '전송 시작 p99 중앙값',round(median(x['launch_p99_ms'] for x in rows),3))
            if any(r < high for r in failed):
                print('비단조 결과, 해당 구간의 재현성을 확인한다.')
        common = min(highs)*4//5
        if common:
            for name in LEGACY:
                group = name,case,common
                batches = ([primary[group]] if group in primary else []) + extras[group]
                require(batches, f'missing 80% run for {name} {case} {common}')
                for rows in batches:
                    print(case, name, '공통 80%',common,'p99 ms, CPU µs, 최고 RSS KiB 중앙값',
                          *[round(median(x[k] for x in rows),3)
                            for k in ('p99_ms','cpu_us_per_ok','peak_rss_kib')])


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('files', type=Path, nargs='+')
    runs = [json.loads(p.read_text()) for p in parser.parse_args().files]
    if any(run.get('schema')=='m8' for run in runs):
        from m8_report import report as m8_report
        for run in runs:
            if run.get('schema')!='m8':
                parser.error('report M7 and M8 separately')
            m8_report(run)
    elif len(runs) == 1:
        report(runs[0])
    else:
        combined(runs)
