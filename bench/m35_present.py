"""Generate Markdown and a dependency-free offline report from the same tables."""

import argparse
import json
from collections import Counter
from html import escape
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "results/m35"
MD = HERE / "M35.md"
HTML = HERE / "M35.html"
CASES = {"F": "12,000 RPS", "W": "동시 128", "H": "동시 32"}
STAGES = {
    "normal": "A 정상",
    "impact": "A 업무 장애",
    "standby": "B 단독",
    "recovered": "A 복귀",
}
LABELS = {
    "static": "정적",
    "public": "공개",
    "get": "승인 조회",
    "post": "주문",
    "deny": "거절",
}


def read(name):
    return json.loads((DATA / name).read_bytes())


def pct(v):
    return f"{v:+.3f}%" if abs(v) < 0.1 else f"{v:+.2f}%"


def ms(v):
    return f"{v / 1000:.3f}"


def range_of(metric, precision):
    return f"{metric['median']:,.{precision}f} ({metric['low']:,.{precision}f}~{metric['high']:,.{precision}f})"


def assemble(d):
    perf = d["perf"]
    groups = perf["groups"]
    rows = perf["samples"]
    service = d["service"]
    phases = service["phases"]
    t = service["timeline_us"]
    f = groups["F"]
    paths = read("features.json")["rows"]
    builds = read("build.json")
    raw = read("service.json")
    posts = [
        r["sent"]
        for r in raw["requests"]
        if r["phase"] in STAGES and r["kind"] == "post"
    ]
    parts = []

    def h(title):
        parts.append(("h", title))

    def p(text):
        parts.append(("p", text))

    def table(head, body):
        matrix = [head.split("|")] + [list(map(str, row)) for row in body]
        assert all(len(r) == len(matrix[0]) for r in matrix)
        parts.append(("table", matrix))

    def med(g, a, key):
        return g["arms"][a][key]["median"]

    h("지금 적용할 수 있는 범위")
    p(
        "정적 SPA와 외부 세션 인증을 한 HTTPS 사이트에 두고 A/B 주문 원점과 HTTP/2 SSE를 함께 운영하는 구성을 로컬에서 검증했다. 위험이 남은 지점은 높은 동시성의 수용량과 고정 부하의 지연 변동이다. 독립 장비에서 확인할 때까지 운영 전환을 보류한다."
    )
    table(
        "영역|판정|근거",
        [
            ("제품 기능", "확인", "첫 실행 3건, 회귀 8묶음, 한 프로세스의 계약 19건"),
            (
                "기본 프록시",
                "조사 필요",
                f"F 절대 기준 {perf['fixed_pass']}/{perf['fixed_windows']}구간. p99 두 배 초과 2/4쌍",
            ),
            (
                "합성 주문",
                "조건부 확인",
                "400건 중 378 성공, 의도한 403 거절 20건, 주입한 503 실패 2건",
            ),
            (
                "독립 시험 도구",
                "로컬 검증",
                "F와 정상 혼합 S의 역할별 수집·병합. W·H 병합은 합성 원장",
            ),
            ("독립 실측", "미실행", "승인된 시험망과 물리 장비 증빙 필요"),
            ("운영 전환", "보류", "M22.5의 원인 미확정. 직결 여유도 2배 미만"),
        ],
    )
    table(
        "조건|성공 RPS X → K|짝 변화|CPU µs/성공 X → K|짝 변화|p99 ms X → K|짝 변화",
        [
            [
                c + " · " + CASES[c],
                *[
                    v
                    for key, n in (("rps", 1), ("cpu", 2), ("p99", 3))
                    for v in (
                        f"{med(groups[c], 'X', key):,.{n}f} → {med(groups[c], 'K', key):,.{n}f}",
                        pct(groups[c]["median_pct"][key]),
                    )
                ],
            ]
            for c in CASES
        ],
    )
    p(
        "X는 M22.5 갱신 후 재구축판, K는 M34 일반판이다. 각 판의 4구간 중앙값과 같은 블록에서 계산한 K/X 변화율의 중앙값을 구분한다. W에서 두 방식으로 구한 p99 변화의 부호가 다르다."
    )
    timeline = [
        ("첫 업무 503", t["first_503"]),
        ("두 번째 503", t["second_503"]),
        ("B 첫 성공", t["first_b"]),
        ("인증서 교체", t["rotation"]),
        ("A 첫 복귀", t["first_back_a"]),
        ("지연 회복 확인", t["latency_recovered"]),
        ("설정 원복", t["rollback"]),
    ]
    parts.append(("timeline", [(k, f"{v / 1e6:.3f}초") for k, v in timeline]))
    h("혼합 서비스에서 느려진 요청")
    p(
        f"한 프로세스에서 HTTPS 연결 4개를 재사용했다. 정적 HTML은 1,024바이트, 승인 주문 본문은 {min(posts)}~{max(posts)}바이트다. 예비 100건에서 전체 p99 {ms(service['selection']['e_p99_us'])}ms, 출발 대기 p99 {ms(service['selection']['arrival_p99_us'])}ms였다. 예비 조건에 따라 초당 {service['selection']['rate']}건을 선택하고 단계마다 100건을 예약했다. 단계 사이에는 장애 제어와 복귀 관측 시간이 있다. 이 비율과 지연 목표는 합성 시험 가정이다."
    )
    table(
        "구간|예약|200|403|503|미발송|p50 ms|p95 ms|p99 ms|최대 ms",
        [
            [
                title,
                *[
                    x[k]
                    for k in ("scheduled", "ok", "denied", "injected_503", "missing")
                ],
                *[ms(x[k + "_us"]) for k in ("p50", "p95", "p99", "max")],
            ]
            for phase, title in STAGES.items()
            for x in [phases[phase]["totals"]]
        ],
    )
    p(
        "정상일 때 인증 조회 p95는 1.215ms, 공개 고정 응답은 0.699ms였다. B 단독 구간은 각각 1.216ms와 0.440ms다. A 장애 주입 때 조회 p95는 1.314ms였다. 인증과 업무 원점, 응답 종류가 달라 차이를 인증 비용만으로 설명할 수 없다. 정상과 B 단독의 조회 지연은 비슷했지만 장애 구간에 주문 2건이 실패했다."
    )
    p(
        "지연은 예정 시각부터 본문 확인까지이며 실패·거절 응답도 포함한다. 단계별 주문과 거절은 각 5건이므로 개별 값과 최댓값을 우선한다. 의도한 403은 정상 거절이다. 업무 503은 예측한 오류여도 사용자 실패에 남겼다."
    )
    table(
        "구간|경로|예약|성공|거절|실패|누락|p50|p95|p99|최대|개별 지연 ms",
        [
            [
                title,
                LABELS[k],
                *[x[a] for a in ("scheduled", "ok", "denied", "errors", "missing")],
                *[ms(x[a + "_us"]) for a in ("p50", "p95", "p99", "max")],
                " · ".join(ms(v) for v in x["samples_us"])
                if x["samples_us"]
                else "원장",
            ]
            for name, title in STAGES.items()
            for k in LABELS
            for x in [phases[name]["paths"][k]]
        ],
    )
    h("장애·인증서 교체·설정 원복")
    p(
        "점검은 계속 성공했다. A의 두 번째 503을 받은 뒤 2.505ms 후 처음 B의 성공 응답을 받았다. 이는 두 응답의 관측 차이다. 두 실패가 각각 5초 뒤 만료되는 범위를 원점 헤더 전송과 응답 수신 시각으로 좁혔다."
    )
    table(
        "관측 사건|실습 시작 후 경과|해석",
        [
            (
                "제외 확인",
                ms(t["excluded_observed"]) + " ms",
                "업무 실패 2건, B만 사용",
            ),
            ("SSE 시작", ms(t["sse_first"]) + " ms", "B에서 H2 첫 데이터"),
            (
                "새 TLS 검증",
                ms(t["new_tls"]) + " ms",
                "새 지문과 이름 확인. 두 번째 사이트 지문 유지",
            ),
            *[
                (
                    f"실패 {i} 만료 범위",
                    f"{ms(lo)}~{ms(hi)} ms",
                    "첫 만료로 A 선택 가능" if i == 1 else "남은 실패 소멸",
                )
                for i, (lo, hi) in enumerate(t["expiry_bounds"], 1)
            ],
            (
                "A 재편입",
                ms(t["first_back_a"]) + " ms",
                "실패 한 건이 남았을 때 첫 성공",
            ),
            ("두 실패 해소 확인", ms(t["clear_observed"]) + " ms", "서버 관측 상태"),
            (
                "지연 회복 확인",
                ms(t["latency_recovered"]) + " ms",
                "복귀 후 p95가 정상의 1.5배 이내, p99 ≤10ms",
            ),
            (
                "SSE 마지막 데이터",
                ms(t["sse_last"]) + " ms",
                "인증서 교체와 원복에 걸쳐 6.144초 유지",
            ),
        ],
    )
    p(
        "인증기는 쿠키와 요청 정보를 검사하고 승인된 사용자·그룹만 업무 원점에 전달했다. 채점 중 주문은 20건 중 18건이 성공했다. 기능 확인과 예비 구간을 포함하면 인증 수신 194건, 업무 수신 166건, 점검 수신 96건이다. 인증 거절·인증기 503의 업무 전달, 중복 POST와 신원 불일치는 0건이었다. 응답이 끊긴 별도 POST는 한 번 전달된 뒤 502를 받았다. 주문 결과는 미확정으로 남겨야 한다."
    )
    p(
        "동일한 기존 HTTPS 연결의 다음 요청과 새 연결 모두 설정 세대 1 → 2 → 2 → 3을 따랐다. 무효 설정은 거절됐고 이전 TOML을 재적용했다. 교체 전 H2 SSE는 원복 뒤에도 데이터를 받았다. 자동 HTTPS 주문과 WebSocket·gRPC·H3를 이 통합 서비스에서 동시에 실행하지 않았다."
    )
    table(
        "시점|PSS KiB|RSS KiB|FD|활성 요청|허가 사용|대기|은퇴 세대|A/B/인증 연결",
        [
            [
                label,
                *[
                    r[k]
                    for k in (
                        "pss_kib",
                        "rss_kib",
                        "fd",
                        "active_requests",
                        "upstream_in_use",
                        "upstream_waiting",
                        "retired_generations",
                    )
                ],
                "/".join(str(r["upstream"][k]) for k in ("A", "B", "auth")),
            ]
            for key, label in [
                ("start", "기동"),
                ("warm", "예열 후"),
                ("held", "제외 중"),
                ("rotated", "교체 후"),
                ("clear", "실패 만료"),
                ("rollback", "원복"),
                ("quiet", "부하 해제"),
            ]
            for r in [service["resources"][key]]
        ],
    )
    p(
        "정지점에서 인증기와 원점의 유휴 연결 3개는 유지됐고 종료 뒤 모두 닫혔다. PSS는 예열 뒤보다 949KiB 높았다. 짧은 실습에서 잔류량만 확인했다."
    )
    h("교차 비교와 동일 바이너리 대조")
    p(
        "Ryzen 5 7600의 물리 코어 6개를 분리했다. 제품은 논리 CPU 0·1, 원점은 5·4, 발생기는 2·3과 그 SMT 짝 8·9를 사용했다. cgroup CPU 할당량과 메모리 상한은 없었다. 채점 중 스로틀링 증가는 0이었다. 물리 장비와 커널은 공유했다."
    )
    p(
        "두 판에 같은 HTTP/1.1 재사용 요청과 1 KiB 본문 검사를 적용했다. 최대 유휴 32개, 원점 허가 128개, 대기·재시도 0, 접근 로그 기본 끔이다. 각 구간은 예열 1초, 측정 3초다. CPU는 측정과 배출을 감싼 프로세스 cgroup 시간 합계를 성공 수로 나눈 값이다. RPS에는 배출 시간을 포함했다. p99는 발생기 히스토그램의 버킷 상한이다."
    )
    p(
        "K와 X의 차이에는 인증·헤더 정리, 원점 정책, TLS 관리와 의존성 변화가 함께 들어 있다. 기본 경로에서 외부 인증·압축·능동 점검·업무 실패 창을 켜지 않았다. 이 비교로 한 기능의 기여를 분리할 수 없다."
    )
    table(
        "조건|판|성공 RPS 중앙값 (범위)|CPU µs 중앙값 (범위)|p99 ms 중앙값 (범위)|PSS KiB|FD|신규/1만|재사용 %",
        [
            [
                c,
                a,
                range_of(v["rps"], 1),
                range_of(v["cpu"], 2),
                range_of(v["p99"], 3),
                f"{v['pss']['median']:,.1f}",
                v["fds"]["median"],
                f"{v['new_per_10k']['median']:.2f}",
                f"{v['reuse']['median']:.4f}",
            ]
            for c in CASES
            for a, v in groups[c]["arms"].items()
        ],
    )
    p(
        "메모리와 FD는 구간별 관측 최댓값의 중앙값이다. 신규 연결은 측정 창의 accept 수, 재사용률은 첫 요청이 아닌 수신 비율이다. 예열 경계의 빈 연결 때문에 서로 보수가 아닐 수 있다. K의 PSS는 12쌍 모두에서 높았다. 쌍별 증가율의 중앙값은 F 18.24%, W 8.61%, H 12.35%다."
    )
    table(
        "조건|순서|X RPS|K RPS|Δ RPS|X CPU|K CPU|Δ CPU|X p99|K p99|Δ p99",
        [
            [
                c,
                order,
                f"{x['rps']:,.1f}",
                f"{k['rps']:,.1f}",
                pct(v["rps"]),
                f"{x['cpu']:.2f}",
                f"{k['cpu']:.2f}",
                pct(v["cpu"]),
                f"{x['p99']:.3f}",
                f"{k['p99']:.3f}",
                pct(v["p99"]),
            ]
            for c in CASES
            for i, order in enumerate(("XK", "KX", "KX", "XK"), 1)
            for x, k in [
                sorted(
                    (
                        r
                        for r in rows
                        if r["group"] == "main" and r["case"] == c and r["block"] == i
                    ),
                    key=lambda r: r["arm"],
                    reverse=True,
                )
            ]
            for v in [groups[c]["pairs"][i - 1]]
        ],
    )
    table(
        "조건|RPS 하락|CPU 증가|p99 증가|RPS −5% 초과 하락|CPU +5% 초과|p99 2배 초과|경보",
        [
            [
                c,
                *[
                    str(n) + "/4"
                    for n in (
                        g["losses"],
                        g["increases"]["cpu"],
                        g["increases"]["p99"],
                        *[g["exceedances"][k] for k in ("rps", "cpu", "p99")],
                    )
                ],
                ", ".join(g["alerts"]) or "없음",
            ]
            for c in CASES
            for g in [groups[c]]
        ],
    )
    p(
        "CPU 5% 초과 증가 또는 처리량 5% 초과 하락이 3쌍 이상, p99 두 배 초과가 2쌍 이상이면 조사했다. W 4쌍 연속 하락도 별도로 확인했다. W의 처리량은 3쌍에서 하락했다. 특히 K 17번과 X 20번 모두 신규 연결이 1만 성공당 약 170개였다. H는 앞 두 쌍과 뒤 두 쌍의 방향이 갈렸다."
    )
    table(
        "동일 K 두 구간|Δ RPS|Δ CPU|Δ p99",
        [[c, *[pct(groups[c]["KK"][k]) for k in ("rps", "cpu", "p99")]] for c in "FW"],
    )
    p(
        "K/K의 F p99는 5.079 → 1.311ms였다. K/X의 3·4번째 쌍에서 발생한 큰 차이를 이 반복 변동과 구분하기 어렵다. W의 처리량 변화 중앙값은 K/K 한 쌍의 절대 변화보다 컸지만 방향이 일관되지는 않았다. H는 동일판 반복을 측정하지 않았다. 어느 대조도 통계적 오차 한계를 정하지 않는다."
    )
    table(
        "직결|전 RPS|후 RPS|가장 빠른 프록시 RPS|전 배수|후 배수",
        [
            [
                c,
                *[
                    f"{r['rps']:,.0f}"
                    for r in rows
                    if r["arm"] == "direct" and r["case"] == c
                ],
                f"{groups[c]['fastest_proxy']:,.0f}",
                *[f"{groups[c]['headroom'][k]:.3f}" for k in ("before", "after")],
            ]
            for c in "HW"
        ],
    )
    p(
        "직결에서도 발생기는 두 물리 코어의 논리 CPU 4개 중 3.52~3.78개에 해당하는 CPU 시간을 썼다. 직결 여유가 모두 목표 2배 미만이다. 최대 지속 처리량이나 제품의 절대 한계를 판정하지 않았다."
    )
    h("예약 지연과 출발 후 지연")
    p(
        "F는 구간마다 36,000개 예약을 대조했다. 출발 대기 D와 출발 후 본문 확인까지의 R을 같은 요청의 예약부터 완료까지 걸린 E와 대조했다. R에는 클라이언트·네트워크·제품·원점이 모두 포함된다. E p99 10ms 이하와 오류·미발송 합계 36건 이하를 12구간에서 모두 충족했다. 주 비교 8개와 반복 2개, 보조 진단 2개는 별도다. 주 비교 288,000개 예약 중 미발송은 45건이었다. 구간별 최댓값은 12건이다."
    )
    table(
        "번호|구분|판|D p99 ms|R p99 ms|E p99 ms|누락|E 상위 1%의 D 비중|10ms 초과|발생기 대기 ms|제품 대기 ms|원점 대기 ms",
        [
            [
                x["index"],
                x["group"],
                x["arm"],
                *[f"{x[k]:.3f}" for k in ("launch_p99", "service_p99", "p99")],
                x["missed"],
                f"{x['top']['D']['share']:.1%}",
                x["late"]["n"],
                *[
                    f"{x[k]:.1f}" if x[k] is not None else "—"
                    for k in ("client_wait_ms", "server_wait_ms", "origin_wait_ms")
                ],
            ]
            for x in rows
            if x["case"] == "F"
        ],
    )
    table(
        "대상|집합|건수|D 합/E 합|D만 초과|R만 초과|둘 다 초과|합계만 초과",
        [
            [
                a,
                label,
                r["n"],
                f"{r['D_share']:.2%}" if r["D_share"] is not None else "—",
                *[r["over10"][k] for k in ("D_only", "R_only", "both", "sum_only")],
            ]
            for a in "XK"
            for key, label in [("top", "구간별 상위 1%"), ("late", "10ms 초과")]
            for r in [f["arms"][a][key]]
        ],
    )
    p(
        "K 주 비교에서 10ms를 넘은 8건은 모두 합계로만 넘었다. 추가 진단은 사전 순서 F → W → H에 따라 F만 수행했다. 원점 직결 p99 1.139ms, K 6.652ms였다. K 보조에서 10ms 초과 62건은 D 단독 15, R 단독 32, 합계만 초과 15, 둘 다 초과 0건이다. 발생기 실행 대기도 82 → 328ms로 늘었다. 대기는 스레드 합계다. 제품 밖 지연과 출발 후 지연이 함께 관측돼 원인을 단정할 수 없다."
    )
    p(
        "과거 M22.5의 X/A에서는 F 절대 기준 14/14구간 통과, p99 두 배 초과 주 3/4쌍·보조 0/2쌍, W 처리량 4/4쌍 하락과 짝 변화 중앙값 −3.33%를 기록했다. 당시에는 컴파일러와 의존성이 바뀌었다. 이번 K/X와 표본을 합치지 않았다."
    )
    h("34개 측정 구간 전체")
    p(
        "원점 직결의 CPU·PSS·FD는 원점 기준이다. 나머지는 제품 기준이다. E와 각 지연은 ms, CPU는 성공당 µs다. 34개 구간 모두 응답 불일치·전송 오류·시한 초과 0건이다. 미발송은 별도 열에 남겼다."
    )
    table(
        "번호|구분|조건|판|성공|미발송|RPS|CPU|p50|p95|p99|RSS KiB|PSS KiB|FD|신규|무요청 종료",
        [
            [
                r["index"],
                r["group"],
                r["case"],
                r["arm"],
                r["ok"],
                r["missed"],
                f"{r['rps']:,.1f}",
                f"{r['cpu']:.2f}",
                *[f"{r[k]:.3f}" for k in ("p50", "p95", "p99")],
                *[r[k] for k in ("rss", "pss", "fds", "new", "unused")],
            ]
            for r in rows
        ],
    )
    h("제품 기능과 적용 제한")
    p(
        "설치부터 관리까지 9개 범주 67개 사례를 평가했다. 근거는 이번 실서버 확인 37개, 단위 확인 6개, 과거 실측 9개, 코드·문서 13개, 미검증 2개다. M22의 169개 기능과 46개 계약은 출처로만 연결했다. 이식기 판정은 서버 적용 여부와 별개다."
    )
    table(
        "영역|지원|제한 지원|미지원|미확정|이번 실서버 확인",
        [
            [
                a,
                *[n[k] for k in ("지원", "제한 지원", "미지원", "미확정")],
                sum(
                    x["area"] == a and x["freshness"] == "이번 실서버 확인"
                    for x in paths
                ),
            ]
            for a in dict.fromkeys(x["area"] for x in paths)
            for n in [Counter(x["server"] for x in paths if x["area"] == a)]
        ],
    )
    p(
        "서버 실행에 일반판 1개와 TOML 1개를 썼다. HTTP 예제는 정적 파일도 필요하다. check와 run으로 기동하고 status·reload·metrics·stop을 확인했다. 별도 시험에서 HTTP/2·3 협상, WebSocket, gRPC, 느린 다운로드·취소와 재로드를 확인했다. 자동 발급·갱신은 M34의 격리 CA 근거에 한정한다."
    )
    p(
        "공인 와일드카드 자동 발급, 여러 인스턴스의 발급 저장소 공유, 동적 원점 탐색, 임의 전단 프록시의 신뢰 주소 설정이나 이미 열린 스트림의 즉시 철회가 필요한 서비스는 도입 전에 별도 대책이 필요하다."
    )
    h("실행 조건과 독립 호스트 준비")
    table(
        "빌드|Git 기준|보관 바이트|실측 바이트|보관본 대조|실측 SHA-256",
        [
            [
                a,
                builds["archives"][a]["commit"][:12],
                builds["original"][a]["bytes"],
                builds["rebuilt"][a]["bytes"],
                "일치"
                if builds["original"][a]["sha256"] == builds["rebuilt"][a]["sha256"]
                else "재구축판",
                builds["rebuilt"][a]["sha256"],
            ]
            for a in "XK"
        ],
    )
    p(
        "Rust 1.100.1, 기본 HTTP/3 포함, 각 커밋의 Cargo.lock과 일반 release를 사용했다. PGO와 CPU 전용 플래그는 쓰지 않았다. 동일한 디렉터리 구조에 분리 빌드했다. X의 이전 보관본과 차이가 생긴 원인은 미확정이다. 계측 원점은 K의 잠금 파일과 기존 M17·19·20 계측 패치로 한 번 빌드해 공통 사용했다."
    )
    p(
        "첫 검사는 절대 경로 출력에 상대 경로를 기대해 중단됐다. 다음 검사에서 예제 8080 포트가 이미 사용 중이었다. 확인 로직을 고치고 네트워크를 격리해 예제 원문 그대로 통과했다. 제품 소스와 기존 측정 원본은 유지했다."
    )
    p(
        "역할별 실습 첫 시도에서 HTTPS 시험기의 마지막 POST 배출이 31.743ms로 종료 기준을 넘었다. 직접 연결한 클라이언트에 TCP_NODELAY를 적용하고 같은 기준으로 재검증해 0.059ms를 관측했다. 이 변경은 주 비교와 통합 서비스에는 적용되지 않는다."
    )
    p(
        "같은 커널에서 역할별로 F 36,000건과 S 300건을 실행했다. F 미발송·오류는 0건이었다. S는 285건 성공, 15건 의도한 거절, 인증 수신 105건, 업무 수신 90건이다. S는 17바이트 정적 페이지, H1 SSE를 쓰는 정상 단계다. W·H 역할 병합은 오프라인 합성 원장으로만 확인했다. 분리 장비 실측·외부 부하·공인 발급·L3·L4·PGO·배포는 미실행이다."
    )
    wall = d["timing"]
    table(
        "단계|준비·실패·재실행·정리 포함 초",
        [
            [label, f"{wall['elapsed_s'][key]:.4f}"]
            for key, label in (
                ("first", "첫 실행·회귀"),
                ("perf", "L2 비교·진단"),
                ("service", "통합 혼합"),
                ("demo", "기능 전용"),
                ("hosts", "역할 실습"),
            )
        ]
        + [
            ["외부 여유", "5.0000"],
            ["총계", f"{wall['including_reserve_s']:.4f} / 330"],
        ],
    )
    p(
        "컴파일·일반 단위·정적·오프라인 검산은 별도다. 8번의 실행 시도 중 초기 중단 3건도 계상했다. 서버 최적화 패치는 적용하지 않았다."
    )
    h("다음 우선순위")
    p(
        "첫 과업은 승인된 별도 장비에서 발생기·제품·원점을 분리해 F와 W를 재현하는 것이다. F에서 같은 실행 파일끼리도 지연이 수배 달랐고 W는 직결 여유가 작다. 출발 대기와 출발 후 지연을 분리해야 운영 지연 목표와 수용량을 결정할 수 있다. 두 번째 후보는 세 조건의 모든 쌍에서 증가한 PSS를 유휴·연결·풀·세대별로 구분하는 것이다. 신규 기능의 상주 비용과 장애 후 회수 비용을 분리해 메모리 예산을 정할 수 있다."
    )
    return parts


LINKS = [
    ("기능표 67건", "M35-features.md"),
    ("판정 원장", "results/m35/decision.json"),
    ("시료 CSV", "results/m35/samples.csv"),
    ("재현 절차", "results/m35/reproduce.md"),
    ("주문 실습", "../examples/m35/README.md"),
    ("분리 호스트", "../docs/m35-hosts.md"),
]
TITLE = "Kubio M35 · 제품 평가와 서비스 전환 리허설"


def shared(parts):
    for kind, data in parts:
        if kind == "timeline":
            yield "table", [["장애와 복구", "실습 시작 후"], *map(list, data)]
        else:
            yield kind, data


def markdown(parts):
    lines = [
        "# " + TITLE,
        " · ".join(f"[{k}]({v})" for k, v in [("오프라인 HTML", "M35.html"), *LINKS]),
    ]
    for kind, data in shared(parts):
        if kind == "table":

            def row(cells):
                assert all("|" not in x for x in cells)
                return "| " + " | ".join(cells) + " |"

            lines.append(
                "\n".join(
                    [row(data[0]), row(["---"] * len(data[0])), *map(row, data[1:])]
                )
            )
        else:
            lines.append(("## " if kind == "h" else "") + data)
    return "\n\n".join(lines) + "\n"


CSS = """
*{box-sizing:border-box}
body{margin:0;background:#f4f6f7;color:#142d39;font:15px/1.6 system-ui,sans-serif;word-break:keep-all;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
header{background:#102c3c;color:white;padding:23px 0;border-top:4px solid #19ae9c}
main,.wrap{width:min(1190px,93%);margin:auto}main{padding-bottom:60px}
h1{font-size:clamp(21px,3vw,32px);letter-spacing:-.04em;margin:3px 0 8px}
nav{display:flex;flex-wrap:wrap;gap:5px 19px;font-size:13px}
a{color:#b2eee4;text-underline-offset:3px}
.run{font:600 12px system-ui;letter-spacing:.12em;color:#96d5da}
h2{margin:40px 0 10px;padding-top:12px;border-top:1px solid #b7c6cc;font-size:22px;letter-spacing:-.04em}
h2:first-child{margin-top:14px;border:none}
p{max-width:98ch;margin:10px 0 14px}
.box,.graph{border:1px solid #d5e0e4;background:white;border-radius:10px;margin:14px 0;overflow:auto;box-shadow:0 2px 3px #142d3905}
.box:focus{outline:2px solid #007b71}
table{border-collapse:collapse;font-size:13px;width:100%;white-space:nowrap;text-align:right}
th,td{padding:8px 11px;border-bottom:1px solid #e2eaed}
th{background:#e3ecf0;color:#304b58}
tr:last-child td{border:0}
td:first-child,th:first-child{text-align:left;font-weight:650}
tr:hover td{background:#effbf8}
.verdict table,.flow table{white-space:normal;text-align:left}
.verdict tbody{display:grid;grid-template-columns:repeat(3,1fr)}
.verdict tr{display:block;padding:10px 15px;border:1px solid #e6edef}
.verdict td,.flow td{border:0;padding:0;display:inline}
.verdict td:nth-child(2){margin-left:9px;color:#01645f;font-weight:700}
.verdict tr:nth-child(even) td:nth-child(2),.verdict tr:nth-child(5) td:nth-child(2){color:#a03c19}
.verdict td:last-child{display:block;color:#455c66;margin-top:3px}
.verdict thead,.flow thead{position:absolute;clip-path:inset(50%);width:1px;overflow:hidden}
.flow tbody{display:grid;grid-template-columns:repeat(7,1fr)}
.flow tr{display:block;text-align:center;background:#e5f4f2;border-top:3px solid #078678;padding:9px 1px}
.flow tr:nth-child(-n+2){background:#fff1e7;border-color:#ce572c}
.flow td{display:block;text-align:center;color:#31505d}
.flow td:last-child{font-size:17px;font-weight:680;color:#0e303b}
.headline td{font-weight:600}.headline tr:first-child td:last-child{color:#ac3715;background:#fff1e7}
.graph{padding:18px}.graphs{display:grid;grid-template-columns:repeat(3,1fr);gap:26px}
h3{margin:0 0 6px;font-size:16px}
.gtitle{margin:10px 0;font-weight:650;font-size:14px}
.point{display:grid;align-items:center;grid-template-columns:48px 1fr 72px;gap:6px;font-size:12px;margin:3px 0}
.point span:last-child{text-align:right}
.track{background:#edf2f3;height:9px}
.bar{height:100%;background:#476786}
.point.k{margin-bottom:10px}.k .bar{background:#008575}
.graph small{color:#426270}
@media(max-width:830px){
.graphs{grid-template-columns:1fr;gap:5px}
.verdict tbody,.flow tbody{grid-template-columns:1fr 1fr}
.verdict tr{padding:8px}.verdict td:last-child{font-size:12px}
.headline table,.headline tbody,.headline tr,.headline td{display:block;text-align:left}
.headline thead{position:absolute;clip-path:inset(50%);width:1px;overflow:hidden}
.headline tr{display:grid;grid-template-columns:1fr auto}
.headline td{padding:4px 10px}
.headline td:first-child{grid-column:1/-1;background:#e3ecf0}
.headline td:nth-child(even)::before{content:attr(data-col) "  ";font-size:11px;color:#526675}
.headline td:nth-child(odd):not(:first-child){text-align:right}
}
@media print{.box{overflow:visible;box-shadow:none}table{font-size:8px}td,th{padding:2px}h2{break-after:avoid}tr,.graph{break-inside:avoid}}
"""


def plots(d):
    out = [
        '<section class="graph"><h3>블록별 표본 · X와 K</h3><small>F는 전체 지연 p99, W와 H는 성공 처리량이다. 막대는 조건별로 0부터 해당 최댓값까지다.</small><div class="graphs">'
    ]
    for case, label in CASES.items():
        key = "p99" if case == "F" else "rps"
        rows = [
            r
            for r in d["perf"]["samples"]
            if r["case"] == case and r["group"] == "main"
        ]
        cap = max(r[key] for r in rows)
        title = "p99 ms" if case == "F" else "RPS"
        out.append(f'<div><div class="gtitle">{case} · {label} / {title}</div>')
        for block in range(1, 5):
            for arm in "XK":
                v = next(
                    r[key] for r in rows if r["block"] == block and r["arm"] == arm
                )
                val = f"{v:.3f}" if case == "F" else f"{v:,.1f}"
                out.append(
                    f'<div class="point {arm.lower()}"><span>{block} · {arm}</span><div class="track"><div class="bar" style="width:{100 * v / cap:.3f}%"></div></div><span>{val}</span></div>'
                )
        out.append("</div>")
    return "".join(out) + "</div></section>"


def html(parts, d):
    links = "".join(
        f'<a href="{v}">{k}</a>' for k, v in [("Markdown", "M35.md"), *LINKS]
    )
    lines = [
        f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{TITLE}</title>
<style>{CSS}</style></head>
<body><header><div class="wrap"><div class="run">KUBIO / M35　·　LOOPBACK　·　X / K</div><h1>{TITLE}</h1><nav>{links}</nav></div></header>
<main>"""
    ]
    title = TITLE
    for i, (kind, x) in enumerate(shared(parts)):
        if kind == "table":
            cls = {2: "verdict", 3: "headline", 5: "flow"}.get(i, "")
            lines.append(
                f'<div class="box {cls}" tabindex="0" role="region" aria-label="{escape(title)} · {escape(x[0][0])}"><table><thead><tr>'
            )
            lines.extend(f'<th scope="col">{escape(c)}</th>' for c in x[0])
            lines.append("</tr></thead><tbody>")
            for r in x[1:]:
                lines.append("<tr>")
                for key, value in zip(x[0], r, strict=True):
                    name = escape(key.removesuffix(" X → K"))
                    lines.append(f'<td data-col="{name}">{escape(value)}</td>')
                lines.append("</tr>")
            lines.append("</tbody></table></div>")
            if cls == "flow":
                lines.append(plots(d))
        else:
            if kind == "h":
                title = x
            tag = "h2" if kind == "h" else "p"
            lines.append(f"<{tag}>{escape(x)}</{tag}>")
    lines.append("</main></body></html>")
    return "\n".join(lines) + "\n"


def compare(md, web):
    from html.parser import HTMLParser

    class Tables(HTMLParser):
        def __init__(self):
            super().__init__()
            self.rows = []
            self.cell = False

        def handle_starttag(self, tag, attrs):
            if tag == "tr":
                self.rows.append([])
            self.cell = tag in ("th", "td")

        def handle_endtag(self, tag):
            self.cell = False

        def handle_data(self, text):
            if self.cell:
                self.rows[-1].append(text)

    tables = Tables()
    tables.feed(web)
    rows = [
        [s.strip() for s in line[1:-1].split("|")]
        for line in md.splitlines()
        if line.startswith("| ") and not line.startswith("| ---")
    ]
    assert tables.rows == rows and rows
    for line in md.splitlines():
        if line and line[0] not in "|#[":
            assert "<p>" + escape(line) + "</p>" in web
    print(f"{len(rows)} table rows agree")


def main():
    from hashlib import sha256

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    if not __debug__:
        ap.error("requires assertions")
    if (
        sha256((DATA / "decision.json").read_bytes()).hexdigest()
        != "f59408c2d3a3f3e76a4d44ad1c9941e886c7f54e58b6da6b9b980f12b22d0841"
    ):
        ap.error(
            "M35 narrative is tied to the reviewed decision. Review new measurements separately."
        )
    d = read("decision.json")
    parts = assemble(d)
    md = markdown(parts)
    web = html(parts, d)
    compare(md, web)
    for path, data in ((MD, md), (HTML, web)):
        if args.check:
            assert path.read_bytes() == data.encode(), path
        else:
            path.write_text(data)


if __name__ == "__main__":
    main()
