"""Verify the run matrix before producing a release comparison."""
import argparse
import json
from pathlib import Path
from statistics import median

from run import CASES, EXE_SHA, sha, summary


def report(data):
    assert data['executable']['caddy']['sha256'] == EXE_SHA
    assert data['protocol'] == 'h1 keep-alive'
    assert len(data['parity']) == 9
    for path, body in CASES.values():
        status, headers, size, digest = data['parity']['GET ' + path]
        assert status == 200 and (size, digest) == (len(body), sha(body))
        assert headers['Content-Type'] == 'text/plain; charset=utf-8'
    rows = data['rows']
    assert data['summary_min_median_max'] == summary(rows)
    repeat = data['repeats']
    if repeat >= 5:
        assert data['warmup_s'] >= 15 and data['measurement_s'] >= 60
    print('| 구분 | 서버 | 성공 RPS 중앙값 (범위) | p50 / p95 / p99 ms | CPU µs/성공 | 최고 RSS KiB¹ | 오류 / 누락 합계 |')
    print('|---|---|---:|---:|---:|---:|---:|')
    for case, label in [('fixed','고정'),('static','정적'),('proxy','프록시')]:
        for server in ['kubio', 'caddy']:
            samples = [r for r in rows if r['case']==case and r['rate']==0 and r['server']==server]
            if not samples:
                continue
            if [r['repeat'] for r in samples] != list(range(repeat)):
                raise ValueError(f'incomplete {server} {case} series')
            for r in samples:
                assert r['seconds'] >= data['measurement_s']
                assert r['p50_ms'] <= r['p95_ms'] <= r['p99_ms']
                assert r['ok'] > 0 and r['timeouts'] <= r['errors']
            def med(key):
                return median(r[key] for r in samples)
            rates = [r['rps'] for r in samples]
            elapsed = ' / '.join(f'{med(k):.3f}' for k in ['p50_ms','p95_ms','p99_ms'])
            errors, missed = (sum(r[k] for r in samples) for k in ['errors','missed'])
            print(f"| {label} | {server} | {median(rates):,.0f} ({min(rates):,.0f}~{max(rates):,.0f}) "
                  f"| {elapsed} | {med('cpu_us_per_ok'):.2f} | {med('peak_rss_kib'):,.0f} | {errors} / {missed} |")
    print('\n¹ 실행별 100ms 간격 RSS 관측 최댓값의 중앙값이다.')
    for r in rows:
        if r['rate']:
            planned = r['rate'] * data['measurement_s']
            assert r['ok'] + r['errors'] + r['missed'] == planned
            assert r['slo'] == (r['ok'] > 0 and r['p99_ms'] <= 10 and r['errors']+r['missed'] <= planned*.001)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('file', type=Path)
    report(json.loads(parser.parse_args().file.read_text()))
