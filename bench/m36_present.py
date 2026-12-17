"""Publish both offline M36 reports from one replayed decision."""

import argparse
import json
import re
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from statistics import median

import m36_cold
import m36_contract
import m36_fixed
import m36_life_check
import m36_perf_verify

HERE = Path(__file__).resolve().parent
ROOT = HERE / "results/m36"


def table(header, rows):
    n = header.count("|") + 1
    lines = ["|" + header + "|", "|" + "---|" * n]
    for r in rows:
        assert len(r) == n
        lines.append(
            "|" + "|".join(str(x) if x is not None else "미측정" for x in r) + "|"
        )
    return "\n".join(lines)


def subset(group, pool, arm, phase):
    return [
        j["phases"][phase]
        for j in group
        if j["arm"] == arm and j["n"] == pool and j["block"]
    ]


def report(d, build):
    p = d["pools"]
    best = p["64"]
    g = d["perf"]["groups"]
    b = d["budget"]
    # Fixed conclusions below describe only the published run.
    assert d["decision"] == "hold" and d["holds"] == ["F p99"] and d["primary"]
    sections = []
    add = sections.append
    add("# Kubio M36 · 상주 메모리와 첫 사용 비용")
    add(
        f"HTTP 원점 풀 64개를 모두 사용한 뒤 후보 B는 현행 K보다 PSS를 {best['pss']:,.1f} KiB({best['pct']:.2f}%) 줄였다. 네 쌍 모두 절감했다. 초당 12,000건의 고정 부하에서 p99가 두 배를 넘은 쌍이 {g['F']['exceedances']['p99']}/4라 채택을 보류했다. 배포 기준은 K다."
    )
    add(
        table(
            "사용 사례|이번 판단|운영자가 확인할 점",
            [
                [
                    "작은 사이트",
                    "현행 유지",
                    "단일 풀의 정지점과 지속 부하 중 최고치는 다르다",
                ],
                [
                    "HTTP 풀 64개",
                    "메모리 기준 통과",
                    "익명 PSS도 줄었다. HTTPS 원점이 있으면 TLS 준비를 유지한다",
                ],
                [
                    "인증 주문·재로드",
                    "각 판 19개 계약과 24회 회수 확인",
                    "이전 세대와 원점 소켓을 회수해도 익명 페이지가 남았다",
                ],
                [
                    "운영 전환",
                    "보류",
                    "독립 호스트에서 F 지연과 W 처리량을 확인해야 한다",
                ],
            ],
        )
    )
    add(
        "[실행·복원 절차](results/m36/reproduce.md) · [정지점 CSV](results/m36/checkpoints.csv) · [성능 CSV](results/m36/samples.csv) · [별도 F](results/m36/fixed.csv) · [판정 원장](results/m36/decision.json) · [실험 패치](results/m36/candidate.patch) · [운영 안내](../docs/operations.md)"
    )
    add("## 64개 풀의 절감 효과")
    add(
        "주 지표와 후보를 build.json에 먼저 고정했다. 1·16·64개 경로가 각각 다른 HTTP 풀을 사용한다. 원점 주소는 같고, 풀마다 하나의 다른 소켓으로 요청 경로와 본문을 확인했다. HTTP/1.1 클라이언트 하나를 유지한 채 마지막 응답 후 40ms부터 20ms 간격으로 세 번 읽었다. 풀 한 개의 경우 첫 응답 표본을 먼저 얻고 40ms를 더 기다렸으므로 사용 표본은 약 80ms 후부터다. 상태 조회 전 총 PSS의 가운데 표본을 쓰고, 원점과의 유휴 연결이 풀 수와 같은지 확인했다."
    )
    add(
        table(
            "풀|K 중앙값|B 중앙값|절감 KiB|절감률|절감 쌍|익명 절감|파일 절감|K/K 절대 변동",
            [
                [
                    n,
                    r["k"],
                    r["b"],
                    r["pss"],
                    f"{r['pct']:.2f}%",
                    f"{r['wins']}/4",
                    r["anon"],
                    r["file"],
                    f"{abs(r['pairs'][0]['pct']):.2f}%",
                ]
                for n, r in p.items()
            ],
        )
    )
    add(
        "절감량 K−B와 절감률 100×(K−B)/K의 중앙값은 각각 짝별로 구했다. 총량·익명·파일의 중앙값도 독립적이다. 64개에서 1,024 KiB 및 5% 이상, 3/4쌍 이상 절감, K/K 절대 변동 초과를 모두 요구했다. 1·16개 풀에서도 5% 초과 증가가 3쌍이면 중단한다. K/K는 규모별 한 쌍이며 아래에 모든 관측을 실었다."
    )
    add(
        table(
            "풀|순서|K|B 또는 두 번째 K|절감 KiB|절감률|익명 차|파일 차",
            [
                [
                    n,
                    f"{i} · {q['order']}",
                    q["k"],
                    q["b"],
                    q["pss"],
                    f"{q['pct']:.2f}%",
                    q["anon"],
                    q["file"],
                ]
                for n, r in p.items()
                for i, q in enumerate(r["pairs"])
            ],
        )
    )
    add(
        table(
            "풀|판|기동|첫 응답 후|모두 사용|상태 조회 후|사용 시점 범위|익명|파일",
            [
                [
                    n,
                    a,
                    *[
                        median(s["pss"] for s in subset(d["scored"], n, a, t))
                        for t in ("ready", "first", "used", "queried")
                    ],
                    f"{min(s['pss'] for s in used)}…{max(s['pss'] for s in used)}",
                    *[median(s[k] for s in used) for k in ["anon", "file"]],
                ]
                for n in (1, 16, 64)
                for a in "KB"
                for used in [subset(d["scored"], n, a, "used")]
            ],
        )
    )
    add(
        "src/proxy.rs에서 파싱한 대상 중 HTTPS가 있는지 확인한다. B의 src/proxy/transport.rs는 HTTP와 h2c만 있는 풀에서 신뢰 루트 복제와 rustls 클라이언트 설정 생성을 건너뛴다. 평문 커넥터가 HTTPS를 거절한다. HTTPS가 하나라도 있으면 기존 CA 읽기·검증과 ALPN 설정을 준비 단계에서 끝낸다. 일반·WebSocket 클라이언트, 허가, 실패 상태와 유휴 연결은 계속 풀별로 유지한다. 첫 요청으로 초기화를 미루지 않았다."
    )
    add(
        "별도 대조에서 HTTP 풀 64개의 기동 직후 익명 PSS는 K 2,104 → B 1,080 KiB, HTTPS 풀 64개는 2,100 → 2,096 KiB였다. 두 HTTPS 대조는 기동까지만 측정했다. 같은 실행 파일로 떠 있는 다른 프로세스는 찾지 못했다. 파일 페이지 차이를 제외해도 다중 HTTP 풀에서는 익명 메모리 감소가 관측된다. 단일 풀에서는 파일 매핑의 영향이 커서 같은 비율을 기대할 수 없다."
    )
    add("## X와 K의 차이는 언제 나타났나")
    add(
        table(
            "M35 재계산|관측 최고 PSS K−X KiB|K/X 변화|FD 차이 4쌍",
            [
                [
                    c,
                    d["history"][c]["kib"],
                    f"{d['history'][c]['pct']:.2f}%",
                    ", ".join(
                        str(row["fd"][1] - row["fd"][0])
                        for row in d["history"][c]["pairs"]
                    ),
                ]
                for c in "FWH"
            ],
        )
    )
    add(
        "M35의 main만 같은 조건·블록으로 묶었다. 각 조건 4/4에서 K가 컸다. H의 양쪽 FD 최고치는 모두 77개였고 W에서 FD가 23개·30개 적을 때도 K의 PSS가 높았다. 두 최고치의 시각은 다를 수 있다. 당시 파일·익명 분해는 없다. 당시 주문 서비스의 예열 10,478 → 해제 11,427 KiB는 유휴 연결 세 개가 남은 관측이었다. 별도의 M34 인증서 이력 비용을 더하지 않는다."
    )
    base = [r for r in d["diag"] if r["kind"] == "base"]
    add(
        "새 프로세스마다 최소 고정 응답 또는 원점 한 곳으로 시작했다. 관리 명령 없이 기동·첫 응답·총 17회 요청 후를 순서대로 관측했다. 각 칸은 KiB 단위로 전체 / 익명 / 파일이다."
    )
    add(
        table(
            "구성|판|기동|첫 응답|예열",
            [
                [
                    "단일 원점" if r["n"] else "고정 응답",
                    r["arm"],
                    *[
                        " / ".join(
                            str(r["phases"][t][key]) for key in ("pss", "anon", "file")
                        )
                        for t in ("ready", "first", "used")
                    ],
                ]
                for r in base
            ],
        )
    )
    add(
        "단일 HTTP 원점에서는 기동 시 이미 K가 974.5 KiB 컸다. 예열 후 두 번씩의 중앙값은 X 6,404.5 → K 7,623 KiB다. 차이 1,218.5 중 파일 1,180.5, 익명 38 KiB다. 같은 실행의 첫 예열 표본에 인접한 실행 파일 코드 매핑 차이는 1,106 KiB였다. X도 HTTP 풀에서 TLS를 준비했으므로 B의 절감 원인으로 이 증가를 설명할 수 없다."
    )
    add("### 정지점의 매핑 분해")
    add(
        "예열 첫 표본의 rollup 뒤에 smaps를 별도로 읽었다. heap은 식별 가능한 힙, 익명 매핑은 이름 없는 영역 등이며 할당자별 소유권은 미분류다. 쓰기 시 복사된 영역의 분류, 매핑별 절삭과 표본 시차 때문에 물리 페이지 분류와 일치하지 않을 수 있다. 표의 차액은 rollup에서 매핑 합계를 뺀 값이다."
    )
    add(
        table(
            "시험|판|전체|코드|읽기 전용|쓰기 가능|라이브러리|heap|스택|익명 매핑|기타|차액",
            [
                [
                    label,
                    r["arm"],
                    s["mapped_pss"],
                    *[
                        s["maps"][k]
                        for k in (
                            "code",
                            "ro",
                            "rw",
                            "libraries",
                            "heap",
                            "stack",
                            "anonymous",
                            "unknown",
                        )
                    ],
                    s["mapped_pss"] - sum(s["maps"].values()),
                ]
                for label, rows in (("진단", base), ("중간판", d["bridge"]))
                for r in rows
                if r["kind"] == "base" and r["n"]
                for s in [r["phases"]["used"]]
            ],
        )
    )
    add(
        "M31~M33도 같은 단일 원점으로 순서와 역순을 실행했다. 같은 M32조차 두 예열 표본에서 8,091과 10,184 KiB로 달랐다. 상주 코드 페이지에는 인접 페이지가 함께 들어올 수 있어 함수별 실행량으로 환산할 수 없다. 초기 파일 상주 증가와 작은 익명 증가까지 확인했다. 어느 한 기능이나 누수에 귀속할 근거는 부족하다."
    )
    add("## K의 경로·풀·연결별 비용")
    add(
        "각 행은 별도 프로세스다. 같은 경로 수에서 이름 있는 풀 하나를 공유하거나 경로마다 다른 풀을 배정했다. 기동 후 세 열은 HTTP만 실제로 요청했다. 수치는 총 PSS / 익명 PSS(KiB)다."
    )

    def cell(s):
        return f"{s['pss']} / {s['anon']}" if s else "—"

    add(
        table(
            "판|원점|경로|풀|기동|첫 응답|모두 사용|조회 후",
            [
                [
                    r["arm"],
                    {"pool": "HTTP", "tls": "HTTPS", "tls_ca": "HTTPS 지정 CA"}[
                        r["kind"]
                    ],
                    r["r"],
                    r["n"],
                    *[
                        cell(r["phases"].get(t))
                        for t in ["ready", "first", "used", "queried"]
                    ],
                ]
                for r in d["diag"]
                if r["kind"] in ("pool", "tls", "tls_ca")
            ],
        )
    )
    add(
        "K의 64경로에서 1 → 64풀로 바꾸면 기동 익명 PSS는 880 → 2,108 KiB, 모두 사용한 뒤 1,072 → 3,296 KiB다. 한 풀을 쓰면서 경로만 16 → 64개로 늘리면 기동 익명 PSS는 776 → 880 KiB다. src/config.rs와 src/route.rs에서 이름 있는 풀은 Arc로 참조한다. 인라인 원점과 인증 경로는 별도 풀을 만들며 매처·헤더·재작성 자료는 경로가 가진다. 풀 생성 비용과 실제 연결 비용이 함께 증가하므로 선형 단가로 계산하지 않는다."
    )
    raw = json.loads((ROOT / "diag.json").read_bytes())
    add(
        table(
            "클라이언트|단계|PSS|익명|파일|기동 대비 익명|원점 연결|사용 허가|FD|스레드",
            [
                [
                    z["clients"],
                    z["name"],
                    s["pss"],
                    s["anon"],
                    s["file"],
                    s["anon"] - r["points"][0]["rows"][0]["anon"],
                    z["origins"],
                    z.get("status", {}).get("upstream_in_use", "—"),
                    s["fd"],
                    s["threads"],
                ]
                for r in raw["rows"]
                if r["job"]["kind"].startswith("connections")
                for z in r["points"]
                for s in z["rows"]
            ],
        )
    )
    add(
        "한 풀에서 TCP만 연 뒤 원점이 응답을 보류하도록 하고, 응답 후 원점 소켓 16개와 클라이언트를 유지했다. 활성 단계의 익명 PSS는 유휴보다 32개에서 860 KiB, 128개에서 3,132 KiB 컸다. src/server.rs의 연결 태스크부터 server/data.rs의 요청 처리, 프록시 본문과 소켓 버퍼까지 함께 작동한다. 동시 요청을 해제해도 당장 페이지가 반환되지는 않았다. 태스크·버퍼별 바이트와 커널 소켓 비용은 PSS만으로 나눌 수 없다."
    )
    add("## 보호 기능과 회수")
    add(m36_life_check.markdown(d["life"]))
    add(
        "src/proxy/passive.rs의 실패 시각 큐는 유효 실패 시 용량을 확보한다. 기본 성공 부하의 증가분에 이를 배분하지 않았다. tls/monitor.rs는 활성 대상을 추적하며 tls/history.rs는 256개 사건 참조를 위한 공간을 준비한다. 조회 중인 독자는 불변 사실을 유지한다. 인증서 세대 전체를 보관하지 않는다. 정상 교체 대조와 비교해 긴급 교대군의 교체 후 익명 차이는 100 KiB, 이력 조회 뒤 차이는 336 KiB였다. 전환 로그와 일시적인 직렬화도 포함되며 사건 객체의 크기로 환산할 수 없다."
    )
    add(
        "원점 B와 후보판 B를 구분한다. 주문 실습에서 원점 B가 SSE를 담당했다. 실습 해제 후 예열 대비 K +454 KiB, 후보 +592 KiB이며 양쪽 모두 유휴 연결 세 개가 종료 때 닫혔다. 별도 반복 실험은 16→24회에서도 정리 후 익명 PSS가 K 44 KiB, 후보 20 KiB 증가했다. 장기 정체 여부는 미확인이다. 은퇴 세대·허가·연결을 관측했고 타이머별 할당량은 측정하지 않았다."
    )
    add("## 전송 경로와 첫 사용")
    add(m36_contract.markdown(d["contract"]))
    add(
        m36_cold.markdown(d["cold"]).replace(
            "HTTPS 새 원점 연결", "HTTPS 새 연결 요청 전체"
        )
    )
    add(
        "본시험의 첫 HTTPS는 8/8 전체 협상이며 뒤따른 WSS는 별도 TCP 연결에서 8/8 TLS 세션을 재개했다. 첫 WSS 지연은 본시험에서 4/4쌍 늘었지만 추가 16쌍 중 7쌍 증가했고 짝별 차이 중앙값은 −17.5µs였다. 독립 K/K 8쌍의 절대 변동 중앙값은 81µs였다. 첫 동시 사용의 오류나 시한 초과는 관측하지 않았다."
    )
    add(
        m36_perf_verify.markdown(d["perf"]).replace(
            "클라이언트 종료 50ms 후", "클라이언트 측정 및 정리 종료 후 최소 50ms 뒤"
        )
    )
    add(m36_fixed.markdown(d["fixed"]))
    add(
        "별도 F에서 채점 최고 PSS의 K−X는 +1,417과 +1,052 KiB였다. M35 방식으로는 +1,417과 +933 KiB다. 두 번째 X는 미발송 48건과 p99 10.486ms로 절대 기준에 미달했다. 불리한 표본도 포함했다. H는 한 쌍에서 +1,354 KiB, W는 +511 KiB였다. 파일 PSS 증가는 H +1,426, W +1,135 KiB였고 익명 차이는 각각 −72, −624 KiB였다. 과거 증가 방향은 다시 관측했지만 크기는 환경과 부하에 따라 달랐다."
    )
    add("## 판정과 다음 시험")
    add(
        "F의 주 비교에서 두 배를 넘은 후보 시료는 6·9·12번이다. 세 구간의 발생기 실행 대기 합은 각각 335·312·238ms였고 짝이 된 K는 86·85·73ms였다. 같은 요청의 상위 1%에서 출발 전 D의 시간 비중은 65·60·44%다. 출발 후 R도 늘었으며 여기에는 발생기·네트워크·제품·원점이 포함된다. 스레드 대기의 합은 요청별 지연과 일대일로 대응하지 않는다. 8번 K도 116건이 10ms를 넘었다. 시료를 빼거나 K/K 차이를 공통 오차로 쓰지 않았다."
    )
    add(
        "일반판 주 비교와 반복 대조의 F 10구간은 절대 기준을 모두 만족했다. 상대 조사 기준에 따라 B의 제품 반영을 보류한다. CPU와 처리량은 별도 중단 기준을 넘지 않았다. M35 직결 여유는 H 1.874~1.890배, W 1.674~1.707배였다. 이번 시험으로 최대 지속 처리량이나 M22.5 경보의 원인을 확정할 수 없다. 다음은 승인된 독립 발생기·원점에서 F 지연과 W 처리량을 확인하고 같은 후보의 영향을 분리하는 일이다."
    )
    add("## 실행 조건과 재검산")
    add(
        table(
            "판|release 바이트|SHA-256",
            [
                [a, build["arms"][a]["bytes"], build["arms"][a]["sha256"]]
                for a in ("X", "K", "B", "lean")
            ],
        )
    )
    add(
        "제품은 Rust 1.100.1, 각 잠금 파일, 기본 HTTP/3 포함 일반 release로 비교했다. lean은 호환성 검사 전용이다. 별도 계측 원점은 Rust 1.98.0이며 M35와 바이너리 해시가 일치한다. 새 X와 K는 M35의 측정 해시와 일치한다. X와 M22.5 원보관판은 해시가 다르다. M35와 K의 제품 소스는 같다. K와 B의 의존성·기능·제한은 같으며 PGO나 호스트 전용 최적화를 쓰지 않았다."
    )
    add(
        "제품 CPU 0·1, 원점 5·4, 발생기 2·3·8·9를 사용했다. 역할마다 서로 다른 물리 코어 두 개다. 상위 cgroup에서 CPU 할당량 제한은 관측되지 않았다. 유휴 상한 32, 허가 128, 대기·재시도 0, 접근 로그 꺼짐이다. 물리 호스트는 하나다. PSS는 공유 페이지를 분담해 계산한 상주량으로 가상 예약량·할당 요청 바이트·실행 파일 크기와 다르다. 정지점 및 약 200ms 간격 관측 사이의 짧은 최고치는 놓칠 수 있다."
    )
    add(
        table(
            "단계|준비·dry-run·정리 포함 초",
            [[k, f"{s:.3f}"] for k, s in b["steps"].items()],
        )
    )
    add(
        f"실서버 {b['wall']:.3f}초, 이 중 L2 {b['L2']:.3f}초, 외부 여유 5초 포함 {b['with_margin']:.3f}/330초다. 빌드·정적·일반 단위·오프라인 검산은 [별도 기록](results/m36/verification.txt)에 담았다. 원격 부하, 장시간 시험, PGO, 발급·배포를 실행하지 않았다."
    )
    return re.sub(r"\n{3,}", "\n\n", "\n\n".join(s.strip() for s in sections)) + "\n"


STYLE = """
*{box-sizing:border-box}body{background:#f3f6f8;color:#1e2e3e;margin:0;font:16px/1.65 system-ui,sans-serif;word-break:keep-all;overflow-wrap:anywhere}main,nav{margin:auto;padding:0 4%;max-width:1240px}
h1,h2,h3{line-height:1.32;letter-spacing:-.03em}h1{font-size:clamp(1.8rem,4vw,3rem);margin:.7em 0 .5em}h2{margin-top:2.2em;border-top:1px solid #abc2cc;padding-top:1em}h3{margin-top:1.7em}
a{color:#005d76;text-underline-offset:4px}nav{display:flex;gap:1em;overflow:auto;white-space:nowrap;padding-top:1em;font-weight:650}
.panel{background:#122e3e;color:#fff;padding:1.25em;border-radius:12px;font-variant-numeric:tabular-nums}.panel b{font-size:1.15em;color:#ffc783}
.bars{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr) minmax(0,1fr);gap:1em;margin:1em 0}.bars small{display:block;letter-spacing:.06em}
.track{background:#294456;margin:.45em 0;border-radius:5px}.bar{color:#102732;display:block;background:#98ddcf;padding:.15em .55em;white-space:nowrap;border-radius:5px;font-weight:600}.base{background:#c0d3e1}
.scroll{width:100%;margin:1.2em 0;overflow:auto;max-height:34em;background:white;border:1px solid #cad8e1;border-radius:8px}
table{border-spacing:0;min-width:100%;font-size:.89rem;white-space:nowrap;text-align:right;font-variant-numeric:tabular-nums}
td,th{padding:.48em .72em;border-bottom:1px solid #e8edf2}th{position:sticky;top:0;color:#173e4e;background:#dfeef1;z-index:1}
tr:nth-child(even){background:#f5fafb}tr:hover{background:#fff1d7}td:first-child,th:first-child{position:sticky;left:0;text-align:left;background:#edf2f6;font-weight:600}th:first-child{z-index:2}
.scroll:first-of-type td{text-align:left;white-space:normal;min-width:9em}
footer{padding:3em 0} @media(max-width:640px){.bars{grid-template-columns:1fr;gap:.5em}.panel{padding:1em}h2{font-size:1.3rem}table{font-size:.82rem}body{font-size:15px}.bar{padding:0 .6em}.scroll{max-height:27em}}
"""


def inline(text):
    return re.sub(r"\[([^\]]+)\]\(([-.\w/]+)\)", r'<a href="\2">\1</a>', escape(text))


class Cells(HTMLParser):
    def __init__(self):
        super().__init__()
        self.seen = []
        self.active = False

    def handle_starttag(self, tag, attrs):
        self.active = tag in ("td", "th")

    def handle_data(self, data):
        if self.active:
            self.seen.append(data)

    def handle_endtag(self, tag):
        self.active = False


def dashboard(d):
    cards = []
    for n in ("1", "16", "64"):
        r = d["pools"][n]
        cards.append(f"""<div><small>HTTP 풀 {n}개</small><div class="track"><span class="bar base">K　{r["k"]:,}</span></div>
        <div class="track"><span class="bar" style="width:{100 * r["b"] / r["k"]:.3f}%">B　{r["b"]:,}</span></div>
        짝별 절감 {r["pss"]:,} KiB</div>""")
    return (
        '<section class="panel"><b>채택 보류 · 현행 K 유지</b><div class="bars">'
        + "".join(cards)
        + "</div>각 규모의 K 기준으로 그린 총 PSS 중앙값(KiB) · 독립 프로세스 4쌍 · 표는 가로로 스크롤할 수 있습니다.</section>"
    )


def render(md, d):
    content = []
    nav = []
    expected = []
    header = ""
    for block in md.strip().split("\n\n"):
        if block.startswith("#"):
            level, title = block.split(" ", 1)
            n = len(level)
            header = escape(title)
            anchor = "s" + str(len(content))
            content.append(f'<h{n} id="{anchor}">{header}</h{n}>')
            if n == 1:
                content.append(dashboard(d))
            elif n == 2:
                nav.append(f'<a href="#{anchor}">{header}</a>')
        elif block.startswith("|"):
            rows = [
                [v.strip() for v in r.strip().strip("|").split("|")]
                for r in block.splitlines()
            ]
            assert all(len(r) == len(rows[0]) for r in rows)
            assert all(re.fullmatch(":?-+:?", s) for s in rows[1])
            content.append(
                f'<div class="scroll" role="region" aria-label="{header}" tabindex="0"><table>'
            )
            for i, row in enumerate(rows):
                if i == 1:
                    continue
                expected.extend(row)
                tag = "td" if i else "th"
                cells = "".join(f"<{tag}>{escape(v)}</{tag}>" for v in row)
                content.append(f"<tr>{cells}</tr>")
            content.append("</table></div>")
        else:
            content.append("<p>" + inline(block) + "</p>")
    html = (
        """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<title>Kubio M36 · 상주 메모리와 첫 사용 비용</title><style>"""
        + STYLE
        + '</style></head><body id="top"><nav aria-label="목차">'
        + "".join(nav)
        + "</nav><main>"
        + "\n".join(content)
        + '<footer><a href="#top">처음으로 돌아가기</a></footer></main></body></html>\n'
    )
    audit = Cells()
    audit.feed(html)
    assert audit.seen == expected
    return html


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--check", action="store_true")
    args = p.parse_args()
    if not __debug__:
        p.error("requires assertions")
    d = json.loads((ROOT / "decision.json").read_bytes())
    md = report(d, json.loads((ROOT / "build.json").read_bytes()))
    for suffix, body in [("md", md), ("html", render(md, d))]:
        path = HERE / ("M36." + suffix)
        if args.check:
            assert path.read_text() == body, path
        else:
            path.write_text(body)


if __name__ == "__main__":
    main()
