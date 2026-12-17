# 진행 상황 · 2026-12-17

## M37 전단 주소·접근 제어·속도 제한 후보 보류

[판정과 비용](bench/M37.md) · [검산](bench/results/m37/reproduce.md) · [격리 실습](examples/m37/README.md) · [후보 운영 안내](docs/m37-client.md). 제품은 K다. [M35 기능표](bench/M35-features.md)의 R07은 현행판에서 미지원이다.

|영역|이번에 확인한 내용|남은 제한|
|---|---|---|
|전단과 인증|후보 N의 HTTPS 주문 31건. 같은 H2 연결에서 A 제한, B 승인, C 관리 접근 거절. 전단 변경·잘못된 설정 거절·원복과 인증서 교체 확인|N에서만 가능하다. 직접 접속 통제와 신뢰 전단의 입력 정제가 필요하다.|
|주소별 제한과 자원|경계 106건, 32개 연결에서 승인 8건과 제한 24건, 포화·회수와 gRPC 4건. 정책 생략 M35 주문 19건 통과|실제 QUIC 이동과 장기·다중 프로세스 검증은 하지 않았다.|
|기본 경로와 전환|F 절대 기준 10/10 통과. p99 두 배 초과 2/4쌍으로 채택 보류. W와 H는 중단 기준에 이르지 않았다.|K/K에서도 변동이 컸다. 승인된 독립 호스트에서 F·W를 확인할 때까지 운영 전환을 보류한다.|

아래는 이전 기록이다.

## M36 상주 메모리 분석 · 후보 채택과 운영 전환 보류

[판정](bench/M36.md) · [오프라인 HTML](bench/M36.html) · [검산 방법](bench/results/m36/reproduce.md) · [운영 중 측정](docs/operations.md#상주-메모리-확인). 제품은 M35에서 사용한 K를 유지한다. 후보 B는 [재현 패치](bench/results/m36/candidate.patch)로만 보존했다.

| 영역 | 확인한 사실 | 한계와 다음 조치 |
|---|---|---|
| 작은 사이트 | 단일 HTTP 원점 17회 사용 후 X보다 K의 PSS가 1,218.5 KiB 컸다. 파일 기반 차이가 1,180.5 KiB였다. | 코드 매핑 차이가 크다. 특정 기능별 할당이나 누수로 귀속할 수 없다. |
| HTTP 전용 풀 | 64개 풀 모두 사용 후 불필요한 TLS 준비를 생략한 B가 4/4쌍에서 절감했다. 짝별 중앙값 1,434.5 KiB, 15.29%다. | 혼합·HTTPS 원점은 TLS 준비를 유지한다. 제품에 절감 효과를 반영하지 않았다. |
| 서비스 수명 | K와 B의 주문 계약 각 19/19, 반복 회수 각 24회. 정리 후 은퇴 세대·허가·원점 연결 0, 예열 대비 PSS +272 / +275 KiB | 60ms 유휴 시한을 준 반복군이다. 장기 추세는 미확인이다. |
| 지연·처리량 | K/K와 K/B 고정 부하 10구간의 절대 기준 통과. B의 p99가 3/4쌍에서 K의 두 배를 넘었다. W 처리량은 3/4쌍 하락했다. | 발생기 출발 전후 모두 느려졌다. 승인된 별도 장비에서 F·W를 우선 검증한다. |

아래는 과거 기록이다. 각 검산기는 해당 마일스톤의 소스와 함께 사용한다.

## M35 제품 평가 · 운영 전환 보류

[종합 판정](bench/M35.md) · [오프라인 HTML](bench/M35.html) · [기능표](bench/M35-features.md) · [실습](examples/m35/README.md) · [원본 검산](bench/results/m35/reproduce.md). M34 일반판을 그대로 사용했다. 67개 사례 중 이번 실서버에서 확인한 37개와 단위 확인 6개를 이전 근거와 구분했다.

| 영역 | 이번에 확인한 내용 | 제한과 다음 조치 |
|---|---|---|
| 첫 실행·웹·전송 | 기본·HTTP/3 제외판 기동, 로컬 HTTPS와 관리 명령, 파일·H2·H3·WebSocket·gRPC 개별 회귀 | 첫 HTTPS의 8080 점유 시 주소와 포트를 함께 바꾼다. 자동 발급·갱신은 M34 기록에 한정한다. |
| 인증·업무 연속성 | 한 프로세스에서 SPA와 외부 세션, A/B 업무 장애, 인증서 교체, H2 SSE와 설정 원복을 확인했다. 혼합 400건 중 378건 성공, 403 거절 20건, 주입한 503 실패 2건 | 원점 수신 뒤 502가 난 별도 주문의 처리 결과는 미확정이다. 재전송 전 주문 번호로 확인한다. |
| 기본 경로 비용 | F 12/12 절대 기준 통과, 주 비교 p99 두 배 초과 2/4쌍. W 처리량 하락 3/4쌍, 짝 변화 중앙값 −2.96% | K/K 지연 변동이 크고 직결 여유가 2배에 못 미쳤다. 다음 우선순위는 [승인된 독립 장비에서 F·W 재현](docs/m35-hosts.md)이다. |
| 분리 시험 준비 | 역할별 F·S 루프백과 합성 원장 병합, 실패 기록과 거절 검사 | 독립 실측 미실행. M22.5의 경보 원인은 미확정이다. |

아래는 당시 기록이다. 과거 검산은 해당 커밋의 별도 복사본을 사용한다.

## M34 최근 인증서 이력 채택 · 운영 전환 보류

[실측과 판정](bench/M34.md) · [재현과 검산](bench/results/m34/reproduce.md) · [실습](examples/m34/README.md). 시험 환경에서 `set -o pipefail` 후 `sha256sum --quiet -c bench/results/m34/SHA256SUMS`와 `python3 -B bench/m34_verify.py | cmp - bench/results/m34/decision.json`을 실행한다.

| 제품 기능 | 검증된 사용 사례 | 남은 제한과 우선순위 |
|---|---|---|
| 인증서 운영 | `cert events`로 수집을 멈추고 로그가 막힌 사이의 긴급 1,004ms와 정상 교체를 확인했다. 격리 CA 만료 뒤 복구도 확인했다. | 프로세스별 256건. 외부 통지와 장기 저장은 별도다. |
| 장애 감지와 수집 | 현재 위험과 최근 진입, 수집 실패, 재시작·덮어쓰기 공백을 로컬 Prometheus에서 구분했다. | 실제 운영 주기와 외부 수신은 검증하지 않았다. |
| 인증·라우팅·프록시 | [주문](bench/M31.md) 장애 2건, 원점 전환·복귀와 기존 H2 SSE를 갱신 중 재검증했다. 거절 수신과 중복 POST는 0건이다. | 이미 열린 스트림과 새 인증 요청의 수명을 구분해야 한다. |
| 정적 서비스와 이식 | [사이트 34건·리스너 매핑 스트림 12건](bench/M26.md), [인증·재작성](bench/M29.md) 등 검증한 입력만 지원한다. | 이번에는 이식기 단위 회귀만 실행했다. 미지원 조합은 계속 차단한다. |
| 처리량과 운영 전환 | [M22.5](bench/M22_5.md)의 고정 부하 절대 기준은 통과했지만 상대 p99와 동시성 128 처리량 위험이 남았다. | 다음 우선순위는 분리된 호스트에서 실제 서비스 구성으로 지연과 수용량을 대조하는 전환 리허설이다. |

수동 17·자동 24·선택형 수집 7·기존 주문 9와 추가 3·CLI 제어 15건이 통과했다. 첫 저장 장애 주입은 검증 요청 대기에서 끝났고 동일 조건으로 재실행했다. [미검증 목록](docs/deferred-validation.md)과 다음 개발 지시를 확인한다. 아래는 마일스톤별 당시 기록이다.

## M33 인증서 경보와 운영자 진단 채택 · 운영 전환 보류

[결과와 사건 시각](bench/M33.md) · [검산](bench/results/m33/reproduce.md) · [실습](examples/m33/README.md). `kubio cert status -c site.toml --only-problems --check`와 조회 없는 경보, 선택형 Prometheus 수집을 추가했다. 수동 23·자동 18·실제 수집 8건, 별도 주문 9건과 출력 정체 대조를 통과했다. 장기 장애에서는 만료 8초 전 경고, 3초 전 긴급으로 바뀌었다. 기존 리프가 만료된 뒤 다른 이름은 정상이고, 새 리프로 전체 연결이 복구됐다. 잔여 시간은 UTC 정수 초다.

3.003초의 긴급 상태는 수집 사이에 끝나 현재값에서는 놓쳤다. 다음 후보는 소유자 소켓에서 최근 전환을 사이트별로 조회하고 누락 범위를 확인하는 기능이다. M22.5 지연·동시성 128 위험은 독립 호스트 검증 전까지 유지한다.

## M32 무중단 인증서 교체와 자동 HTTPS 복구 채택 · 운영 전환 보류

[결과](bench/M32.md) · [수동·자동 실습](examples/m32/README.md) · [재현과 검산](bench/results/m32/reproduce.md). Kubio의 운영 문제를 기준으로 네이티브 TOML·명령과 실제 사용자 동작을 검증한다. 참조판 비교는 이식 정확성에 필요한 경우에 진행한다. 과업마다 구현·검증·기록 뒤 커밋과 정상 푸시를 유지한다.

사이트별 인증서 상태·지표와 `cert reload`를 추가했다. 수동 21건, 자동 갱신 중 주문 9건, 장애·복구 16건이 통과했다. 리프 교체 전후에 설정 세대 1과 원점 A의 실패 두 건이 유지됐고, 기존 연결과 새 연결에서 승인한 주문이 B에 한 번씩 전달됐다. 같은 시험 기관·계정으로 만료 전후 복구를 확인했다. 발급 장애가 이어져 재시도가 만료를 넘는 경우가 있었다. 다음 후보는 사이트별 만료 위험 경보다.

기존 CLI의 이식 범위는 그대로다. 공인 발급·운영 배포·장기 검증을 수행하지 않았다. 독립 호스트에서 M22.5 고정 부하 p99와 동시성 128 처리량을 확인하기 전까지 운영 전환을 보류한다.

## M31 주문 실패에 따른 원점 전환 채택 · 운영 전환 보류

[결과](bench/M31.md) · [실습](examples/m31/README.md) · [재검산](bench/results/m31/reproduce.md). 일반판과 zipapp에서 명시적인 원점별 실패 기간을 지원한다. 세션 업무 전용 풀의 P17 네 옵션을 변환했다. 503 두 번 뒤 새 주문은 B, 첫 실패 만료 뒤 A가 받았다. 같은 주문 재전송은 0건이다. 새 HTTPS 56조건은 일치 51, 분산 기준 충족 3, 예상 차이 2다. M30 공통 59조건과 기존 회귀도 새로 실행했다.

Caddy와 주소 공유 및 동일 설정 재로드 후 복귀가 다르다. 주소 공유는 차단한다. 독립 호스트에서 M22.5 고정 부하 p99와 동시성 128 처리량을 검증하기 전까지 전환을 보류한다. 다음 후보는 인증서 갱신 중 세션과 업무 실패 기록을 보존하는 자동 HTTPS 이식이다.

## M30 인증 API의 다중 원점 채택 · 운영 전환 보류

- [결과](bench/M30.md) · [원장 검산](bench/results/m30/reproduce.md) · [주문 실습](examples/m30/README.md). `--auth-input session` 뒤 고정 HTTP 풀의 생략·명시 무작위, 순환, 우선순위와 최소 진행 요청 분산을 이식한다. M29에서 막힌 두 입력이 통과했다. 세 원점 중 B를 제외한 12건에서 A/B/C 수신이 4/0/8에서 6/0/6으로 바뀌었다.
- 새 HTTPS 59조건 중 관측 일치 40, 정책 충족 17, 예상 차이 2, 실패·미실행 0이다. 양쪽 각각 세션 미승인 15건과 Basic 거절 1건의 업무 수신은 0건이다. 전송 장애 시험 POST 22건씩에서 재생은 0건이다. 전체 제외 시 503 본문과 인증 지연 시 응답이 달랐다. 참조판 부분 응답 오류의 신원 출력에 주의한다.
- 준비와 실패를 포함해 241.08/330초를 계상했다. 다음 과업으로 P17 수동 장애 정책 이식을 권한다. `first`에서 점검만 성공하면 업무 503 뒤에도 같은 원점으로 간다. 독립 호스트에서 M22.5 고정 부하 p99와 동시성 128 처리량을 확인하기 전까지 운영 전환은 보류한다.

## M29 인증 경로와 재작성 채택 · 운영 전환 보류

- [결과](bench/M29.md) · [오프라인 검산](bench/results/m29/reproduce.md) · [실습](examples/m29/README.md). 세션 인증 시점 URI와 업무 URI를 구분하고 `--auth-input session`으로 수동 TLS 단일 사이트의 복수 배타 분기와 명시적 변환 한 번을 이식한다. M28 `rewrite`는 통과, `wrong-order` 등 23건은 계속 차단한다.
- 새 HTTPS 79건 중 78건 일치, 다른 Host의 사전 차이 1건. 별도 Kubio 4건, 세대 19건, URI 과대·대조 4건 통과. 기존 M28·M27, 원본 46건과 점검 회귀를 재실행했다. 전체 171.08/330초. 기존 M22.5 지연과 처리량 문제는 독립 호스트 검증까지 보류한다.
- 다음 후보는 인증된 분기 하나에 여러 원점을 두는 구성이다. 현재 CLI는 `session_proxy`로 차단한다. 과거 부하, L3·L4·PGO, 배포는 재개하지 않는다.

## M28 외부 인증 표와 명시적 이식 채택 · 운영 전환 보류

- [HTTPS 판정](bench/M28.md) · [검산](bench/results/m28/reproduce.md) · [로컬 실습](docs/migrate-cli.md#외부-인증-이식). 기존 문자열과 Basic을 보존했다. 수동 TLS 단일 사이트의 외부 인증은 `--auth-input session`을 선택하고 자격 제거·신원 필드·분기 검증을 통과한 경우만 변환한다.
- 동일 입력 51건 중 38건 일치, 13건 사전 허용 차이, 별칭 추가 1건 별도. 네이티브 장애 23건·격리 6건, 잘못된 설정 15종 거절, Basic 47+5건, 기존 46건, HTTP 33건·변형 14건·직렬 11건을 재검증했다.
- 다음 후보는 M29 경로 매칭·재작성·라우팅 우선순위다. 재작성과 보호 순서가 모호한 입력은 계속 차단한다. M22.5 고정 부하 지연과 동시성 128 처리량은 독립 호스트 검증이 필요하다. 아래는 이전 기록이다.

## M27 다중 사용자 Basic 인증과 이식 채택 · 운영 전환 보류

- [실제 원점 수신과 세대별 결과](bench/M27.md) · [검산](bench/results/m27/reproduce.md) · [사용법](docs/migrate-cli.md#basic-인증과-원점-사용자-id-이식). 기존 단일 Argon2id를 유지하고 bcrypt, 고정 계정 목록, realm과 선택적 `X-Authenticated-User` 전달을 지원한다.
- 새 HTTPS 계약 47개가 사전 기준을 충족했다. Caddy와 관측이 같은 것은 42개다. 73바이트 bcrypt 입력 두 개, 다른 Host와 유지 연결 두 개에서 차이가 있었다. 같은 원점의 공개·보호 분기 5개는 별도 통과했다. 새 요청에서 폐기한 자격을 거절하고 이미 열린 SSE는 유지했다. 기존 46개·HTTP 33개·변형 14개와 점검 직렬 11개도 통과했다.
- 다음 후보는 A03 외부 인증 위임과 신원 헤더 전달이다. 독립 호스트의 고정 부하 p99·동시성 128 처리량 미검증으로 운영 전환은 보류한다. 아래는 이전 기록이다.

## M26 점검 횟수 호환 모드와 이식 전 비교 채택 · 운영 전환 보류

- [판정과 실제 수신](bench/M26.md) · [검산](bench/results/m26/reproduce.md) · [사용법](docs/migrate-cli.md). 기존 연속 판정을 유지하고 풀별 `health_counting = "caddy_2_11_9"`를 추가했다. 횟수가 2 이상인 입력은 기본 차단 상태에서 `compare`로 미리 본 뒤 `--probe-counting caddy-2.11.9`를 명시해 이식할 수 있다.
- 직렬 11개에서 기본 판정은 기존 기대값을 모두 유지했다. 선택한 누적 판정은 M25에서 달랐던 6개를 포함해 11개 모두 Caddy 2.11.9와 같은 단계에 같은 원점이 요청을 받았다. 점검이 겹치면 실제 복귀 시점은 다르다. 9세대 격리와 자원 회수, 원본 34개 자동·12개 리스너 매핑, HTTP 33개와 변형 14개를 통과했다.
- 다음 후보는 [M22 A02](docs/m22-matrix.md)다. bcrypt와 복수 사용자 입력 모두 명시적 선택 후에도 차단됐다. 운영 전환은 독립 호스트에서 고정 부하 p99와 동시성 128의 처리량을 다시 확인할 때까지 보류한다. 아래는 이전 기록이다.

## M25 능동 점검 정책 5종 채택 · CLI 부분 지원, 운영 전환 보류

[실측과 단계별 라우팅](bench/M25.md) · [재현](bench/results/m25/reproduce.md) · [설정](docs/proxy.md) · [이식](docs/migrate-cli.md)

- 연속 성공·실패, GET·HEAD, 최종 상태 코드와 계열, 점검 전용 정적 헤더를 채택했다. 관리 소켓에서 연속 결과와 전환에 쓸 수 있는 진행 횟수를 구분한다. 세대 교체 시 동일한 평문 풀의 제외만 인계한다.
- 실패 2·성공 3에서 `FFSSFSSS`를 재생하자 Caddy 2.11.9는 6번째, Kubio는 8번째 직후부터 A로 요청을 보냈다. CLI는 둘 중 하나라도 2 이상이면 전체 파일 게시를 차단한다. M22 원장의 P16은 부분 지원이다.
- 원본은 자동 20+14건과 두 세대의 루프백 리스너 매핑 후 12건을 통과했다. 새 HTTP 판정 33건, 기존 변형 14건, CLI 거절 67건과 파일 보호 9건, 잘못된 서버 설정 52종을 별도로 검증했다. 재시도와 중단 포함 295.86초다.
- 다음 후보는 Caddy 2.11.9 전환 정책의 명시적 호환 모드와 이식 검증이다. 기존 연속 기본값은 유지한다. 독립 호스트에서 [지연과 동시성 128 위험](docs/deferred-validation.md)을 확인하기 전까지 운영 전환을 보류한다. 아래는 당시 기록이다.

## M24 점검 시한 채택 · CLI 제한 채택, 운영 전환 보류

[결과](bench/M24.md) · [재현](bench/results/m24/reproduce.md) · [설정](docs/proxy.md) · [이식 절차](docs/migrate-cli.md)

- `fdafc356d9d4d50de1d50dee23e9946ac16a4e0c`의 M23에서 시작했다. Rust 1.100.1과 기존 잠금 파일을 유지했다. 풀별 `health_timeout_ms`를 추가했다. 생략하면 일반 헤더 시한을 따른다. 이식 도구는 능동 점검을 켠 Caddy 원본에서만 생략한 점검 시한을 5초로 명시한다.
- 원본 20+14건은 자동, 인증 스트림 12건은 두 세대에 루프백 HTTP 주소를 지정해 통과했다. 500ms 점검에서 A 제외를 세 번 확인했고 A에 이미 도착한 일반 요청은 827~833ms 뒤 모두 한 번씩 200으로 완료했다. 11세대 시험에서 유휴 FD가 12개로 유지됐다. 실패·재실행을 포함한 단기 계상 시간은 193.44초다.
- Caddy의 중첩 점검에서 첫 복귀 뒤 재제외가 회차당 6~8회 관측됐다. 다음 후보는 `health_passes`의 연속 성공 판정이다. [독립 호스트 지연 검증](docs/deferred-validation.md)은 계속 보류한다. 이전 단계의 원장과 검산기는 각각 당시 커밋에서 확인한다.

## M23 오프라인 Caddyfile 이식 도구 · 제한 채택, 운영 전환 보류

[설치와 예제](docs/migrate-cli.md) · [판정](bench/M23.md) · [계약 원장](bench/results/m23/decision.json) · [검산](bench/results/m23/reproduce.md)

- 기준선은 origin/main과 일치한 `c0d61fb1491a01de53dab57d132568f612535583`이다. 기존 Rust 1.100.1 일반판 X, 서버 소스, 설정과 잠금 파일을 유지했다. 이식 CLI는 별도 Python 실행 파일로 제공한다. 169개 기능 중 42개 ID에 조건부 규칙을 두고 실제 `kubio check`를 통과한 설정만 게시한다.
- 원본 두 파일 모두 매핑 없이 게시할 수 없었다. 인증 스트림은 루프백 리스너를 지정한 뒤 12/12 통과했다. 사이트 파일은 `health_timeout 500ms`로 20+14건이 차단됐다. 그 줄을 제거한 진단 34건은 별도 통과했다. 변형 14건과 차단·도구 오류 31건을 검증했다. 실제 서버 시험과 보조 검증은 총 23.91초로 계상했다.
- 다음 후보는 P16 원점 점검 전용 시한이다. [독립 호스트 검증](docs/deferred-validation.md) 전까지 트래픽 전환은 보류한다. 아래 각 마일스톤의 명령은 그 시점의 소스 복사본에서 실행한다.

## M22.5 Rust 1.100.1과 의존성 갱신 · 제품 반영, 운영 전환 보류

[판정과 성능](bench/M22_5.md) · [재현](bench/results/m22_5/reproduce.md) · [의존성 원장](bench/results/m22_5/deps/summary.json) · [검사](docs/verification/m22_5-linux-x86_64.txt)

- M22 누적 작업을 `301022dea0bb1b722b47b4a8121567cdee8a00d4`로 보존하고 origin/main에서 확인한 뒤 갱신했다. M22.5 X는 Rust 1.100.1과 두 잠금 파일의 호환 가능한 최신 조합이다. 직접 의존성은 모두 최신, 외부 이름·버전 201개 중 최신 176개, 상위 제약 25개, 미검증 0개다. 일반판 SHA-256은 `03813bc05890a39e41068e758575c3d9b58d40a18a9f5ff609f563c128965015`이다. 선택형 PGO는 새 학습이 필요하다.
- 서비스 계약 46개와 M21 복구 시험을 통과했다. 주 비교 처리량의 쌍별 변화 중앙값은 동시성 32에서 +8.68%, 128에서 −3.33%였다. 12,000 RPS 주 비교에서 X의 p99가 A의 두 배를 넘은 경우는 3/4쌍, 보조 비교는 0/2쌍이었다. 고정 부하 14구간 모두 절대 기준을 통과했다. [분리 호스트 검증](docs/deferred-validation.md)은 남아 있다.
- `python3 -B bench/m22_5_verify.py | cmp - bench/results/m22_5/decision.json`으로 확인한다. 아래 기록의 제품과 명령은 당시 기준이다. M23은 [기능 ID 원장](docs/m22-matrix.json)을 사용하는 Caddy 설정 이식 도구다.

## M22 지연 분리와 Caddy 서비스 계약 · 기능 반영, 운영 전환 보류

[지시](docs/Kubio_M22_Codex_Prompt.md) · [분석](bench/M22.md) · [판정](bench/results/m22/decision.json) · [산점도](bench/results/m22/latency.svg) · [재현](bench/results/m22/reproduce.md) · [검증 기록](docs/verification/m22-linux-x86_64.txt)

- 현재 작업 트리는 M21 B에 경로·쿼리, HTTP 원점 Host, 반복 헤더, 정적 파일 URI와 오류 처리 옵션을 추가한 X다. 일반 release SHA-256은 `197975f733b1886114bf560d8e5c6a22a358ede137298a8c9016afcdb93a9790`이다. 채점 파일과 깨끗한 빌드가 일치한다. 배포, Git 커밋·푸시, PGO 재학습은 하지 않았다.
- 로컬 Caddy와 X는 46개 계약을 모두 통과했고 B는 38개를 통과했다. [기능표](docs/m22-matrix.md) 169개 중 45개가 시험 범위에서 일치한다. [JSON](docs/m22-matrix.json)은 후속 이식의 입력이다. 원점 격리·복구, 제어면 충돌, 비멱등 요청, 취소·허가 반환과 정상 종료 회귀도 통과했다.
- M21의 B/A p99 두 배 초과 3/4쌍은 새 비교에서 0/4다. 동일 B의 p99도 한 쌍에서 3.06배로 뛰었다. 최종 12,000 RPS 주 비교 B와 X 모두 4/4 통과, X/B 두 배 초과 0/4다. 지표 수집 X 한 번은 5.80ms, 동시성 128 한 쌍은 처리량 −11.97%였다. 원인 확정과 지속 용량 판정은 유보한다. 단기 부하 비용은 보수적으로 209.27/330초다.
- `python3 -B bench/m22_verify.py | cmp - bench/results/m22/decision.json`으로 먼저 검산한다. 독립 호스트 지연 검증은 [별도 절차](docs/m22-hosts.md)로 남긴다. 전환 전 조건을 유지하면서 다음 개발은 M23의 검증 가능한 설정 이식 도구로 이어간다. [장기 시험](docs/deferred-validation.md)은 실행·예약하지 않았다. 아래는 이전 단계의 기록이다.

## M21 장애 복구·세대 교체 · 기능 반영, 운영 전환 보류

[지시](docs/Kubio_M21_Codex_Prompt.md) · [결과](bench/M21.md) · [타임라인](bench/results/m21/rehearsal.svg) · [절차와 지표](docs/operations.md) · [재현 명령](bench/results/m21/reproduce.md) · [검사](docs/verification/m21-linux-x86_64.txt)

- 현재 제품은 일반 release M21 B다. M19 배포 파일은 M18 시점의 기준으로 남는다. TOML 기본값은 유지하며 실패 분류와 업로드 취소 격리, 점검 경쟁 방지, 세대별 제외 인계, 제어면 준비·게시와 드레인, 종결 지표와 JSON 로그를 반영했다. B 파일의 SHA-256은 `09b8bfaf6d94716c6f8ac64967f9b62d71c79ae8bf90abb700b34b00fa194a46`이다.
- 한 PID에서 원점 2개 중단·복귀, 구세대 SSE와 인증서 교체, 잘못된 설정 거절, 정상 버전 복구 및 종료를 확인했다. T 225/225 성공, S 예상 503 55건, 쓰기 중복 0건이다. 128개 점유 후 거절·재획득, 다중 스트림과 터널 종료, 로그와 지표 대조가 통과했다.
- L1 14.23초, 장애 L2 18.87초, 성능 L2 139.57초로 총 172.68초다. 동시성 32·128의 쌍별 처리량 변화 중앙값은 −0.30%·+2.48%다. 12,000 RPS p99 목표는 A 4/4, B 3/4이며 B/A 두 배 초과가 3/4쌍이다. 추가 두 쌍에서도 한 번 발생했다. 발생기 출발 지연과 호스트 대기 영향이 있어 원인 미확정이다.
- 다음 과제는 별도 호스트의 발생기와 원점으로 고정 부하 지연을 분리하는 것이다. 해결 뒤 실제 Caddy 사례의 호환성과 마이그레이션을 진행한다. 재학습·4종 재측정·장기 장애·메모리 시험은 [연기 목록](docs/deferred-validation.md)에 있다. 자동 재개하지 않는다. 아래는 과거 단계 기록이다.

## M20 첫 성능 최적화 결산 · 단기 비교 완료

[지시문](docs/Kubio_M20_Codex_Prompt.md) · [오프라인 HTML](bench/M20.html) · [Markdown](bench/M20.md) · [원본과 재현](bench/results/m20/reproduce.md) · [검사 기록](docs/verification/m20-linux-x86_64.txt) · [연기 목록](docs/deferred-validation.md)

- **제품은 M18 X, 배포 방식은 M19 일반판 K와 선택형 P로 유지한다.** 기존 배포 파일을 검증해 Caddy 2.11.9, NGINX OSS 1.30.9, Traefik Proxy 3.8.2와 새로 측정했다. 10.99 + 144.42 + 455.90 = 611.31초다. 기능 검사 6개, 직결 6개, 프록시 85개 시료를 모두 확보했다. 채점용 프록시 요청의 응답 오류와 타임아웃은 0건이었다.
- 1 KiB HTTP/1.1 동시성 32 중앙값은 K 108,156, NGINX 138,776 RPS다. 같은 블록에서 K/N 처리량 −22.08%, CPU/성공 +25.19%, p99 −19.67%다. p99는 방향이 바뀌었다. 12,000 RPS 고정 도착률은 다섯 실행 파일 모두 3/3회 통과했다. 144만 건 중 58건은 시작하지 못했다.
- P는 동시성 32·128에서 각각 중앙값 119,386·114,023 RPS다. 12만은 1/3·1/2회, 15만은 두 빌드 모두 0회다. P/K 성공당 CPU는 −10.86%·−8.82%였다. 128에서는 p99와 신규 접속이 두 번 모두 늘었다. M19의 h2 단일 연결 동반 악화는 0/3회다.
- 직결 여유 1.42·1.53배, SMT 간섭 가능성, NGINX 워커별 연결 편중, 짧은 반복으로 최고 지속 용량과 전면 전환 판단을 유보한다. M21 제안은 **장애와 재로드 시점의 복구 및 자원 반환 관측**이다. L4는 [수동 실행 절차](docs/m20-extended.md)만 준비했다. 별도 요청 전까지 실행·예약하지 않는다.
- 저장소 루트에서 `python3 -B bench/m20_audit.py --check`, `python3 -B bench/m20_present.py bench/results/m20/summary.json --output bench --check`로 검산한다. 기존 실험을 재개하거나 학습하지 않는다. 아래는 당시 단계별 기록이다.

## M19 선택형 PGO 채택 · M20 비교 준비 완료

[지시문](docs/Kubio_M19_Codex_Prompt.md) · [빌드 방법](docs/release.md) · [판정](bench/M19.md) · [원본](bench/results/m19/) · [검증](docs/verification/m19-linux-x86_64.txt)

- **일반판은 M18 X로 유지하고 PGO판은 명시적으로 선택할 때 제공한다.** 제품 소스, 잠금 파일, CPU 기준과 기본 기능은 그대로다. 일반판은 기존 명령으로 빌드한다. 선택형은 전용 작업 경로에서 `python3 -B scripts/release.py all`로 만든다. 학습을 자동 재개하지 않는다.
- 본 채점에서 동시성 32·128 성공당 CPU −11.73%·−10.07%, RPS +16.98%·+10.79%였다. 64 KiB 네 쌍이 개선됐고 h2 1×32 한 쌍은 RPS −11.27%, p99 2.19배였다. 128의 원점 수락/1만 +12.59%와 FD +3.42%, 종료 후 메모리와 고정 부하 누락을 [후속 검증](docs/deferred-validation.md)에 남겼다. 합계 225.26초다.
- [M20 목록](bench/results/m19/m20.json)의 `dist/m19/general/kubio`를 네 제품 일반 배포 비교에 쓰고 `dist/m19/pgo/kubio`는 별도 비교한다. Git에서 제외한 로컬 번들이다. 별도 target과 동일 경로의 빈 캐시에서 두 해시를 재현했다. 경로가 바뀌면 재빌드 해시도 달라졌다.
- `source scripts/env.sh` 후 `python3 -B bench/verify_m19.py`로 검산한다. 번들까지 확인하려면 `--bundle dist/m19`를 추가한다. 새 4종 L3와 장시간 L4는 실행하지 않았다. 아래는 이전 기록이다.

## M18 원점 접속 및 공통 전송 경로 통합 채택

[지시문](docs/Kubio_M18_Codex_Prompt.md) · [판정](bench/M18.md) · [원본](bench/results/m18/) · [검증 기록](docs/verification/m18-linux-x86_64.txt) · [미실행 검증](docs/deferred-validation.md)

- **현재 제품은 M18 X다.** M16 채택본 위에 [검증한 변경](bench/results/m18/candidate.patch)을 적용했다. 실제 제품을 다시 컴파일한 release SHA-256은 채점한 X와 동일한 `44c503b22c75601afa3a7f333b9d3efcc68365b1410a825d322435975f968196`이다. Cargo 의존성, 설정, 런타임 배치와 한도는 유지했다.
- M17 통합 패치 B를 재구성했다. 동시성 32 진단에서 B/A 처리량은 네 블록 중 한 번만 하락했다. 측정 중 실제 양보는 0회였다. X는 원점 접속 경합에서 미시작 접속을 억제하고, 요청 허가와 설정 세대 종료 처리, Host·TLS 이름과 스트리밍 상태 소유권을 개선했다.
- 주 실험 CPU/성공은 동시성 32에서 −3.27%, 128에서 −5.35%로 각각 네 블록 모두 줄었다. 성공 RPS는 +7.53%, +8.77%였다. 128의 원점 접속/성공 1만 건은 −68.25%다. 32의 두 번째 블록과 후속 64 KiB·h2 1×32 첫 비교의 처리량 하락은 재검증 대상이다. h3는 실물 기능만 확인했다.
- `source scripts/env.sh` 후 `python3 -B bench/m18_verify.py`로 패치 재구성과 측정 근거를 검산한다. 다음 제안은 다중화 및 대형 본문에서 준비된 전송이 지연되는 지점을 추적해 흐름 제어와 깨우기 비용을 함께 개선하는 것이다. 아래는 과거 시점의 기록이다.

## M17 원점 연결·전송·메모리 통합 후보 판정 보류

[지시문](docs/Kubio_M17_Codex_Prompt.md) · [설계와 판정](bench/M17.md) · [측정 원본](bench/results/m17/) · [검증 기록](docs/verification/m17-linux-x86_64.txt) · [연기 목록](docs/deferred-validation.md)

- **현재 제품은 M16 B = M17 A다.** 원점 접속 양보, 단일 조각 쓰기, TLS·빈 본문·타이머 소유권 변경은 [격리된 후보](bench/results/m17/candidate.patch)에 보존했다. 마지막 release는 새 A와 같은 SHA-256이다.
- M16의 19.34% 증가는 원점에서 처음 요청을 받은 소켓 수의 블록별 변화율 중앙값이다. 성공 1만 건 기준 증가는 13.62%였다. 이번에는 원점 TCP 수락을 별도로 계측했다.
- H에서 원점 수락/성공 1만 건 −66.00%, CPU/성공 −6.30%, RPS +7.40%였다. D의 CPU/GiB는 +0.41%였다. 후속 1 KiB·동시성 32에서 처리량이 두 번 모두 하락해(−13.32%, −19.70%) 채택을 보류했다. 24회 자원 반환 후 FD는 복귀했고 시작점 보정 PSS 증가는 B가 320 KiB 컸다.
- 재개 시 `source scripts/env.sh`를 실행하고 `python3 -B bench/m17_verify.py`로 현재 제품과 저장 결과를 대조한다. 후속 시험은 끝났다. B′를 실행하거나 이전 패치를 재적용하지 않는다. 다음 제안은 요청 준비부터 전송까지의 깨우기와 실행 대기를 함께 추적하는 것이다.

## M16 프록시 처리 경로 통합 채택

[지시문](docs/Kubio_M16_Codex_Prompt.md) · [판정 및 재현](bench/M16.md) · [원본](bench/results/m16/) · [검증 기록](docs/verification/m16-linux-x86_64.txt) · [연기 목록](docs/deferred-validation.md)

- **제품은 M16 B다.** 미커밋 변경까지 포함한 A 위에 [통합 패치](bench/results/m16/candidate.patch)를 반영했다. 일반 전달 경로에서 설정 세대의 검증된 Host와 재작성 정보를 빌리고, 헤더 정책을 통합하고, URI·본문·통계 소유권을 이동한다. 기존 단일 런타임과 공유 풀·원점 한도, 설정 형식과 보안 정책은 유지한다. release 재빌드 결과와 [검증한 B](bench/results/m16/applied.json)가 일치한다.
- HTTP/1.1 1 KiB 24구간에서 7,203,941건 성공, 오류·누락 0건이다. 성공당 CPU는 동시성 32에서 −6.64%, 128에서 −6.92%로 각각 4/4 개선됐다. 32의 처리량 +9.76%는 A/A 10.85%보다 작다. 10% 동시 개선 목표는 미달했다.
- [후속 12구간](bench/results/m16/follow-summary.json)에서 12,000 RPS와 HTTPS h2 두 연결 구성의 회귀 기준을 통과했다. 128의 p99 +10.02%와 원점 신규 연결 +19.34%, 메모리 차이를 추적한다. [반환 검사](bench/results/m16/retention.json)에서 양쪽 모두 원점까지 닫은 후 FD는 12개, 활성 요청은 0건이었다.
- 프로파일·L1·두 L2는 합계 219.663초다. 새 L3·L4는 미실행이다. M10 4종 수치는 과거 자료이며 다음 종합 비교에는 새 제품 바이너리가 필요하다. M17 제안은 두 HTTP/1.1 읽기 경계의 버퍼 소유권과 보관 상한 개선이다. 아래는 과거 기록이다.

```bash
source scripts/env.sh
(cd bench/results/m16 && sha256sum --quiet -c SHA256SUMS)
python3 -B bench/m16_report.py bench/results/m16/follow.json | cmp - bench/results/m16/follow-summary.json
python3 -B bench/m16_verify.py | cmp - bench/results/m16/applied.json
python3 -B -m unittest discover -s bench -p 'test_m16*.py'
```

## M15 성공당 CPU 절감 실험 완료 · 후보 기각, 현행 유지

[지시문](docs/Kubio_M15_Codex_Prompt.md) · [분석과 재현](bench/M15.md) · [원본](bench/results/m15/) · [검증 기록](docs/verification/m15-linux-x86_64.txt) · [미실행 목록](docs/deferred-validation.md)

- 현행 단일 프로세스·런타임과 2워커, 공유 원점 풀·요청 한도 128에서 A를 다시 측정했다. [후보 패치](bench/results/m15/candidate.patch)는 상대 IP의 X-Forwarded-For 값만 연결당 한 번 생성한다. 동시성 32의 할당 호출은 성공당 27.004 → 24.005회였다. 원점·클라이언트 8쌍과 5종 회귀 검사를 통과했다.
- [24구간 교차 측정](bench/results/m15/primary-summary.json)의 6,881,673건이 모두 성공했다. 동시성 32는 CPU +3.46%로 4회 모두 증가했다. CPU 대조 변동은 0.88%였다. 동시성 128은 CPU +0.89%, 대조 변동 0.89%였다. 처리량 변화율은 각각 −8.64%, −3.42%였다. 대조 처리량 변동이 큰 블록도 보존했다.
- 제품 소스와 기본 설정은 유지했다. 프로파일 42.086초, L1 13.031초, 주 L2 110.656초다. 후속 진입 조건을 충족하지 않아 고정 12k·h2 성능은 미측정이다. 새 L3·L4는 실행하지 않았다. M10~M14 구조 실험을 재개하지 않는다.
- M16 제안은 A에서 성공당 약 2회 관측된 8,192바이트 할당의 호출 위치와 CPU 비용 분리 계측 한 가지다. 아래는 과거 마일스톤의 종료 기록이다.

```bash
(cd bench/results/m15 && sha256sum --quiet -c SHA256SUMS)
python3 -B bench/m15_report.py bench/results/m15/primary.json | cmp - bench/results/m15/primary-summary.json
python3 -B -m unittest discover -s bench -p 'test_m15*.py'
```

## M14 원점 요청 한도 공유 검증 완료 · 현행 유지·구조 실험 종료

[지시문](docs/Kubio_M14_Codex_Prompt.md) · [판정과 재현 절차](bench/M14.md) · [원본과 해시](bench/results/m14/) · [검증 기록](docs/verification/m14-linux-x86_64.txt) · [미실행 항목](docs/deferred-validation.md)

- **정확성 통과.** [경계 검사](bench/results/m14/smoke-summary.json)에서 로컬 64 + 64인 L은 64 / 63일 때 이미 64개를 점유한 쪽에서 128번째 요청을 거부했다. G는 한도 128을 공유해 양쪽 방향 모두 통과했다. A와 G는 129번째를 거절했고 종료 후 잔여 점유는 0이었다.
- [단일 포트 진단](bench/results/m14/cause-summary.json)에서 L의 503은 185건 모두 로컬 허가 부족이었다. 반대편에 1~48개가 남았다. 예열 오류 42건은 별도다. A와 G는 오류가 없었다. M13의 과거 1,077건은 당시 점유를 기록하지 않아 추정으로 남긴다.
- **성능 기준 미달.** [24구간 채점](bench/results/m14/score-summary.json)에서 6,982,582건 모두 성공했다. 동시성 32에서 G/A 처리량 +4.33%, CPU −4.35%, 동시 개선 2/4회였다. 동시성 128에서는 −4.17%, +6.17%로 CPU가 네 번 모두 증가했다. 제품 코드와 설정은 그대로다.
- 외부 경과 L1 14.818초, L2-1 68.054초, L2-2 114.814초였다. M10 L3 51개 시료를 검증해 인용했다. 고정 12k, h2 성능, 새 L3와 L4는 실행하지 않았다.
- 다음 작업은 현행 A의 1 KiB HTTP/1.1 프록시에서 `forward_headers` 호출 경로의 성공당 CPU 비용을 로컬 응답과 대조하여 분리 계측하는 한 가지다.

```bash
(cd bench/results/m14 && sha256sum -c SHA256SUMS)
python3 -B bench/m14_report.py bench/results/m14/score.json
python3 -B -m unittest discover -s bench -p 'test_m1[234]*.py'
```

## M13 단일 포트에서의 실행 구조 비교 종료

[지시문](docs/Kubio_M13_Codex_Prompt.md) · [설계·판정·재현](bench/M13.md) · [원본과 해시](bench/results/m13/) · [검증 기록](docs/verification/m13-linux-x86_64.txt) · [미실행 항목](docs/deferred-validation.md)

- **현행 유지·판정 보류.** 제품 소스와 설정을 유지했다. 임시 빌드에서 한 포트에 SO_REUSEPORT 리스너 두 개를 두고 독립 런타임 R1과 독립 프로세스 C1을 비교했다.
- [주 실험](bench/results/m13/primary-summary.json)에서 처리량과 성공당 CPU의 짝별 변화율 중앙값은 두 포트 R2가 +7.34%와 −6.36%, R1이 +4.10%와 −3.69%, C1이 +3.97%와 −3.41%였다. R1·C1 모두 A/A 처리량 차이 중앙값 8.26%를 넘지 못했다.
- [후속 진단](bench/results/m13/follow-summary.json)에서 동시성 128의 R1은 63 / 65와 74 / 54로 연결이 나뉘었다. 각각 65개와 74개를 받은 쪽에서 503이 85건과 992건 발생했다. A의 503은 없었다. 고정 12k와 h2 성능은 후보가 없어 미실행이다.
- L1은 회귀·수명주기 검사와 A 계측 후 검증기의 prewarm 참조 오류로 12.372초에 중단됐다. 원본을 보존하고 A를 재검산했다. L2-1에서 나머지 세 구성의 계측 후 20구간을 채점했다. 두 L2는 118.239초와 49.192초였다. M10 L3 51시료를 검산해 인용했고 새 L3·L4는 수행하지 않았다.
- M14 제안은 단일 포트 R1의 원점 요청 슬롯만 세트별 64개에서 공유 128개로 바꾸는 대조 실험이다. 독립 풀과 나머지 상한을 고정해 동시성 128의 503과 성공당 CPU, 처리량, p99를 비교한다.

```bash
(cd bench/results/m13 && sha256sum -c SHA256SUMS)
python3 -B bench/m13_report.py bench/results/m13/follow.json
python3 -B -m unittest discover -s bench -p 'test_m1[23]*.py'
```

## M12 단일 프로세스의 독립 런타임 실험 완료

[지시문](docs/Kubio_M12_Codex_Prompt.md) · [판정·재현](bench/M12.md) · [원본](bench/results/m12/) · [검증 기록](docs/verification/m12-linux-x86_64.txt) · [미실행 항목](docs/deferred-validation.md)

- **현행 유지·판정 보류.** 실험용 임시 소스에서만 리스너와 처리 상태를 독립적으로 초기화했다. 실행 워커는 총 2개이며 개별 고정은 껐다. 제품의 소스·기본 설정·의존성은 시작 시점과 동일하다.
- [주 실험](bench/results/m12/primary-summary.json)에서 두 처리 세트를 유지하고 런타임을 분리한 R/S는 처리량 +10.47%, 성공당 CPU −4.85%였다. 네 블록 모두 두 지표가 개선됐다. 현행 대비 R/A는 +10.73%, −6.11%로 처리량이 A/A 차이 14.42%를 넘지 못했다. C/A는 +15.44%, −5.90%였다.
- [후속 비교](bench/results/m12/follow-summary.json)는 C와 R만 수행했다. 동시 32에서 C/R 처리량 +0.35%, 고정 12k에서 C/R CPU +2.42%였고 CPU는 네 번 모두 C가 더 들었다. 고정 부하 8구간 모두 품질 기준을 충족했다. 단일 포트 분배와 HTTPS 성능은 판정하지 않았다.
- L1 9.020초, L2 134.446초와 123.966초에 완료했다. [기본 제품 4종 대조](bench/results/m12/reference.json)를 거쳐 M10 L3를 인용했다. 새 L3와 L4는 실행하지 않았다.
- M13 제안은 이번 포트 배치를 유지하면서 A/A를 각 블록에 분산하고 A/R을 교차해 처리량 이득이 반복 대조 변동을 넘는지 확인하는 실험 하나다. 워커 실행 대기와 CPU 비용, p99를 함께 본다.

```bash
(cd bench/results/m12 && sha256sum -c SHA256SUMS)
python3 -B bench/m12_report.py bench/results/m12/follow.json
python3 -B -m unittest discover -s bench -p 'test_m12*.py'
```

## M11 워커 CPU 고정과 실행 구조 분리 실험 완료

[지시문](docs/Kubio_M11_Codex_Prompt.md) · [판정과 재현 명령](bench/M11.md) · [원본](bench/results/m11/) · [검증 기록](docs/verification/m11-linux-x86_64.txt) · [이관 목록](docs/deferred-validation.md)

- **실행 구조 분리 후속 실험을 권한다.** M7~M10 로컬 제품 상태를 유지했다. CPU 고정 옵션은 추가하지 않았다. tokio_unstable과 TID 매핑은 진단용 임시 빌드에만 적용했다.
- [주 실험](bench/results/m11/primary-summary.json)에서 1프로세스·2워커·공유 풀을 유지하고 실행 워커만 고정했다. 동시 32의 B/A 처리량 변화율 중앙값은 +3.87%로 5%와 A/A 차이 6.02%에 미달했다. 12k CPU는 3/4쌍에서 증가했다. B의 OS 워커 이동은 0회였지만 별도 계측의 핸들러 진입·반환 워커 불일치율은 49.90%였다.
- [후속 비교](bench/results/m11/structure-summary.json)에서 실행 워커를 고정하지 않은 두 프로세스 C는 A보다 네 블록 모두 빨랐다. C/A 중앙값은 처리량 +17.43%, CPU −4.36%, p99 −30.80%였다. 고정한 구성끼리의 D/B는 처리량 +7.51%, CPU −5.21%였다. C/A의 12k CPU는 +7.39%와 −7.57%로 방향이 갈렸다. 단일 원인을 판정할 수 없다.
- L2 두 사이클은 124.335초, 125.119초에 완료했다. [4종 해시와 환경 대조](bench/results/m11/reference.json)를 거쳐 기존 M10 L3를 인용했다. 새 L3와 L4는 실행하지 않았다.
- M12에서는 단일 프로세스 안에서 두 리스너와 리스너별 클라이언트·예산, CPU 허용 마스크를 고정하고 런타임만 2워커 하나에서 1워커 두 개로 분리했을 때 동시 32의 성공당 CPU가 줄어드는지 확인한다.

```bash
(cd bench/results/m11 && sha256sum -c SHA256SUMS)
for phase in smoke primary structure; do
    python3 -B bench/m11_summary.py "bench/results/m11/$phase.json"
done
python3 -B -m unittest discover -s bench -p 'test_m11*.py'
```

## M10 HTTP/1.1 워커·연결 풀 분리 실험 완료

[결과와 재현 명령](bench/M10.md) · [실행 전 상태](bench/results/m10/start.json) · [측정 원본](bench/results/m10/) · [빌드와 검증](docs/verification/m10-linux-x86_64.txt) · [미실행 목록](docs/deferred-validation.md)

- **워커별 풀과 기본 실행 구조 변경을 보류한다.** M7~M9 로컬 제품 소스와 원본을 보존했다. 모든 M10 진단 패치는 별도 소스·빌드 경로에서 실행했다. 기준 실행 파일의 바이트가 실험 전후 일치한다.
- [프로세스 격리](bench/results/m10/primary-summary.json)에서 동시 32의 A/A RPS 차이는 −8.07%였다. AB +9.82%, BA +25.30%로 후속 기준을 넘었다. 12k의 CPU와 p99는 한 방향으로 악화되지 않았지만 BA의 A가 p99 10.617ms를 기록했다. M9의 0.970은 런타임이 훔친 태스크 총수를 업스트림 호출 수로 나눈 값이다.
- [한 프로세스에서 풀만 분할](bench/results/m10/pool-summary.json)한 결과는 A/A +1.78%, AB +0.79%, BA −2.36%였다. 동시 32에서 분할 시 p99가 19.41%, 39.07% 늘었고 예열 뒤 새 원점 연결도 0개에서 각각 1,734개와 626개로 늘었다.
- [h2 별도 진단](bench/results/m10/h2-summary.json)에서 1 × 32와 4 × 8의 실제 TLS 연결과 클라이언트별 동시성을 대조했다. NGINX 워커당 유휴 한도 32의 4 × 8은 워커별 연결이 3대 1에서 4대 0으로 바뀌며 95,973 / 49,595 RPS로 갈렸다. 이 설정은 4종 표에서 제외했다.
- [기본 구성 L3](bench/results/m10/comparison.json)는 518.24초에 51개를 검증했다. HTTP/1.1 동시 32 중앙값은 Kubio / Caddy / NGINX OSS / Traefik Proxy 순서로 99,838 / 35,221 / 139,251 / 47,877 RPS다. 12k는 12/12회 통과했다. 직결 / 최고 프록시가 1.356배여서 최대 처리량 순위는 유보한다. 단기 관측이며 L4는 실행하지 않았다.
- 다음 한 가지 실험은 한 프로세스에서 공유 풀과 워커 2개를 유지하고 두 실행 워커의 CPU 친화도만 공통 마스크와 개별 고정으로 바꾸는 것이다. 미채택 패치와 과거 미완료 실험은 자동 재개하지 않는다.

```bash
(cd bench/results/m10 && sha256sum -c SHA256SUMS)
for phase in primary pool h2; do
    python3 -B bench/m10_report.py "bench/results/m10/$phase.json"
done
python3 -B bench/m10_report.py bench/results/m10/standard.json --against bench/results/m9/standard.json |
    cmp - bench/results/m10/comparison.json
```

## M9 HTTP/1.1 프록시 CPU 진단 완료

[개발 지시](docs/Kubio_M9_Codex_Prompt.md) · [결과와 재현 명령](bench/M9.md) · [측정 원본](bench/results/m9/) · [빌드·회귀 기록](docs/verification/m9-linux-x86_64.txt) · [이관 항목](docs/deferred-validation.md)

- M7·M8 작업 트리를 보존했다. 헤더와 타이머 후보는 각각 기준 상태에서 시험하고 원복했다. 최종 제품 소스와 release 바이너리가 이번 기준과 일치한다. 배포 파일은 변경하지 않았다.
- M8 L3 51개 행을 검증했고 처리량 중앙값 12개가 지시문과 일치했다. M9 마감은 같은 조건 51개를 한 번 수행했다. HTTP/1.1 동시 32의 중앙값은 Kubio / Caddy / NGINX OSS / Traefik Proxy 순서로 97,939 / 34,327 / 139,503 / 43,974 RPS다. 고정률 12,000건/초는 12/12회 통과했다. 직결 / 최고 프록시는 1.414배로 목표 2배 미만이다. 모든 결과는 잠정치다.
- 중단 없이 재검증한 [동시 32 진단](bench/results/m9/controls-clean.json)에서 1,171,153건 모두 슬롯을 즉시 획득했다. 원점은 데이터 소켓 76개를 썼다. 헤더 파싱과 조회 비용을 확인했고 단일 회전 카운터나 유휴 풀 대기가 주원인이라는 근거는 얻지 못했다.
- 첫 대조는 중단 포함 205초로 예산을 넘겼고, 147.10초에 재검증했다. 동시 32의 A/A CPU 차이는 처음 1.34%, 재검증 4.32%였다. 미리 파싱한 헤더 이름은 A/B에서 1.55%, 1.84% 줄였지만 h2 처리량이 양쪽에서 하락하고 고정률 p99가 1.29 → 4.77ms로 늘었다. 타이머 지연 등록은 할당을 요청당 한 번 줄였지만 HTTP/1.1 처리량이 9.95% 낮아졌다. [헤더](bench/results/m9/candidate.patch)와 [타이머](bench/results/m9/timer.patch)는 미채택 실험이다.
- h2 별도 진단에서 두 제품 모두 TLS 연결 하나를 썼다. NGINX는 워커 하나가 모든 요청을 처리했고 워커당 유휴 연결을 16 → 32개로 늘렸을 때 원점 재사용률이 약 80%에서 99.99%로 올랐다. Kubio의 요청 시작은 두 워커에 분산됐다. 마감용 설정은 유지했다.
- 다음 한 가지 실험은 원점·제품 자원을 고정하고 독립 물리 코어를 부하 발생기에 추가한 뒤 직결과 프록시의 여유를 재검증하는 것이다. L4는 실행하지 않았다. 사용자가 별도로 요청하기 전에는 장시간 검증과 미완료 시료를 재개하지 않는다.

```bash
(cd bench/results/m9 && sha256sum -c SHA256SUMS)
python3 -B bench/m9_pairs.py bench/results/m9/{controls-clean,trial}.json
python3 -B bench/m9_pairs.py bench/results/m9/{controls-clean,timer-trial}.json
python3 -B bench/m9_history.py bench/results/m9/standard.json
```

## M8 단기 비교 완료

[통합 지시](docs/Kubio_M8_Unified_Prompt.md) · [결과·병목·재현 명령](bench/M8.md) · [원본](bench/results/m8/) · [회귀 검사](docs/verification/m8-linux-x86_64.txt) · [연기 목록](docs/deferred-validation.md)

- 공통 비교의 기본 대상은 Kubio, Caddy, NGINX OSS, Traefik Proxy다. 제품별 기능 검증은 분리한다. [시작 시점](bench/results/m8/start.json)의 M7 제품 변경과 측정 원본 29개를 보존했다. `bench/rust-origin`은 별도 Cargo 프로젝트이며 제품 의존성은 그대로다.
- L2 직결 2 CPU 중앙값은 Rust 197,349 / Go 129,799 RPS였다. 공통 원점으로 Rust 2 CPU를 선택했다. 제품별 cgroup v2에 NGINX master와 worker를 함께 넣고 원점과 발생기는 각각 별도로 측정했다.
- L3 1 KiB HTTP/1.1 동시 32의 성공 RPS 중앙값은 Kubio 96,528, Caddy 35,163, NGINX 134,681, Traefik 44,902다. 원점 직결 / 최고 프록시가 1.43배이고 발생기와 원점도 같은 호스트여서 최대 처리량 판정은 보류했다. 고정 부하 12,000건/초는 네 제품 모두 3회 통과했다. HTTPS h2에서 NGINX의 원점 연결 재사용률은 81.1%였다. L3까지 신뢰 수준은 Preliminary다.
- 헤더 필터 순회 후보는 프록시·스트리밍·취소·인증서·재로드 회귀 검사를 통과했다. L2에서 A1 성공 RPS가 1.45% 높아졌지만 HTTP/2 처리량이 4.80% 낮아지고 고정 부하 p99가 늘었다. [후보 패치](bench/results/m8/headers.patch)만 역적용한 후 기준 실행 파일과의 일치를 확인했다. 배포 파일은 M7 그대로다.
- M8에서 제안한 업스트림 풀과 비동기 태스크 계측은 M9에서 진행했다. 순수 체크아웃 대기 시간은 미측정이다. A3·B·C와 M7에서 중단한 장기 HTTP/2 검증은 자동으로 재개하지 않는다.

[환경 준비](bench/README.md#준비) 후 아래 명령으로 보존 자료를 검증한다. 새 측정은 `python3 -B bench/m8.py --dry-run`으로 시작한다. L1 smoke는 30초, 기본 L2 quick은 180초, 마감 L3 standard는 600초 이내다. 기동·예열·직결·정리를 포함한다. 중단된 실행은 장비·빌드·설정·인증서·원점·도구·프로파일이 같고 예산이 남은 경우에만 같은 명령에 `--resume`을 더한다. L4 extended는 사용자 별도 요청이 필요하다.

```bash
python3 -B bench/report.py bench/results/m8/standard.json
python3 -B bench/report.py bench/results/m8/{origins,baseline,trial}.json
```

## M7 개발 완료

[개발 지시](docs/Kubio_M7_Codex_Prompt.md)와 12월 15일 사용자 변경 지시를 반영했다. [측정 결과·재현 명령](bench/M7.md), [실행별 JSON](bench/results/m7/), [설계 결정](docs/design.md), [회귀 기록](docs/verification/m7-linux-x86_64.txt)을 확인한다. 보존한 정식 비교는 검증 전략 변경 전에 수행했다. M7 마감 당시 개발 절차는 조건당 3~5초씩 2회였다. 30분 이상 시험과 전체 정식 비교는 [별도 안정성 검증](bench/STABILITY.md)에 이관했다. 장시간 프로세스는 모두 종료했다.

- 기준 커밋 `841a8b9`의 기본 release 해시는 이전 정식 HTTP 결과와 일치했다. 기존 수치 재집계, 같은 실행기 재시험, 체크섬을 확인한 Caddy 2.11.9 비교를 수행했다. 부하 시험은 루프백 자식 프로세스에만 가했다.
- CPU 2개, 1 KiB, 동시 32, 평문 HTTP/1.1의 도착률 비교에서 예열 15초 후 60초씩 5회 모두 통과한 최고 단계는 프록시 Kubio 20,000 / Caddy 15,000건/초, 정적 30,000 / 20,000건/초다. 기준은 예정 시각부터 검증까지 p99 ≤ 10ms, 오류·누락 합계 ≤ 0.1%다. 변경 후 HTTPS h1 재사용은 10,000건/초 30분, 양쪽 모두 누락·오류 0건이었다.
- 변경 후 Kubio는 10,000개를 유지하며 별도 평문 API 20,000건/초를 각 유형에서 5회 모두 통과했다. 유휴 h1, 활성 h1, 유휴 TLS, h2 스트림 순으로 최고 RSS 중앙값이 약 214, 433, 291, 261MiB였다. h2 스트림 10,000개는 TCP 313개다. 시험 설정에서 연결·요청·원점 슬롯은 10,032개다. 제품 기본값은 변경하지 않았다.
- 프로파일에서 기본 P-384 키 교환 연산과 추가 왕복을 확인하고 수신 TLS와 QUIC에 X25519MLKEM768만 추가했다. 직렬 전체 협상과 GET 검증은 초당 430→1,505건, p99 3.061→0.792ms였다. 기존 그룹과 인증서 검증을 유지했다. P-384 전용 경로의 비용은 남는다.
- 두 기능 조합의 빌드·Clippy·테스트, HTTP/1.1·2·3, gRPC, 재로드, 로컬 Pebble의 두 챌린지와 Go 경쟁 상태 검사, 벤치마크 Python 테스트 21개를 통과했다. 변경 후 HTTP/2 30분 재시험은 사용자 지시에 따라 Kubio의 완료된 16분만 보존했다. 이후 4초씩 2회 빠른 비교를 마쳤다. 운영 용량 보증과 원격 CI 검증은 하지 않았다.
- `dist/kubio`는 기본 release 12,229,456바이트로 변경 전보다 약 27.8% 크다. SHA-256은 `68a63f1b838cf3f6b19701a338b271cb4fe680152dd0ff78763b21325c37b931`이다. HTTP/3 제외 빌드는 10,932,472바이트다. `dist`는 Git에서 제외한다.

## M7에서 이관한 연결 검증

같은 서버 프로세스에서 대량 연결을 생성·해제하는 짧은 반복 시험을 추가한다. 해제 직후 FD는 29로 돌아왔고 재접속도 성공했으나 RSS가 높은 상태였다. 반복마다 증가하는지 확인한 후 메모리 최적화 여부를 결정한다. 장시간 추적은 안정성 마일스톤에 남긴다.

[테스트 환경](README.md)을 준비한 셸에서 다음 명령으로 기존 결과를 검증할 수 있다. 과거 2종 재현은 [당시 절차](bench/M7.md#재현-순서)를 참고한다.

```bash
python3 -B -m unittest discover -s bench -p 'test_*.py'
python3 -B bench/report.py bench/results/m7/{sustained,proxy-refine,static-refine}.json
python3 -B bench/tls_report.py bench/results/m7/tls-formal-{before,after}.json
python3 -B bench/capacity.py bench/results/m7/capacity-after.json
```

## M1~M6 기록

M1~M6 로컬 통합 검증과 HTTP/1.1 처리량 정식 비교를 마쳤다. [원본 지시](docs/Rust_Web_Server_Codex_Prompt.md), [설계 결정](docs/design.md), [호환성](docs/compatibility.md), [이전 절차](docs/migration.md)를 함께 확인한다. 프로젝트명은 저장소 이름을 따라 `kubio`로 정했다. 사용자 작업이 없는 빈 저장소에서 시작했다.

### 검증한 범위

Linux x86_64, Rust stable 1.98.0, Python 3.13.14에서 `./scripts/check.sh --pebble` 종료 코드 0을 확인했다. [실행 기록](docs/verification/linux-x86_64.txt)에는 기본 및 경량 빌드의 포맷, Clippy 경고 금지, 단위·프로세스 통합 테스트와 release 빌드 결과가 있다. CI 워크플로는 작성했으며 원격 실행은 하지 않았다.

| 단계 | 실제 실행으로 확인한 항목 |
|---|---|
| M1 | 사례 A·B 파싱, 단일 백엔드, GET·HEAD·POST, 쿼리, keep-alive, 404, 잘못된 설정과 정상 종료. 두 서버 요청 9건 대조 |
| M2 | 다중 사이트와 경계, 조건부·범위 응답 200·206·304·404·416, gzip·zstd 해제, 인증 거절 시 서비스 호출 0건 |
| M3 | 격리 네트워크에서 원본 B 실행, 분산·중단·복귀, POST 1회, SSE 첫 이벤트 0.38ms, 32 MiB 양방향 시험 RSS 9,340→9,816 KiB, WebSocket·취소·회복 |
| M4 | 로컬·수동 TLS와 SNI, h2, gRPC 양방향·트레일러, 인증서 거절. Pebble v2.10.3에서 HTTP-01과 TLS-ALPN-01 각각 주문·재시작·갱신·실패·백오프 |
| M5 | 정상 24회와 오류 24회 재로드 중 일반 요청 710건 성공, 오적용·실패 0건. 표본 FD 16, 작업 7~8, RSS 9,552→9,852 KiB. 기존 응답 완료와 1초 유예 후 장기 연결 종료 |
| M6 | 검증된 h3로 정적·프록시 동시 요청, 다음 스트림 재로드, Alt-Svc, UDP 충돌 시 이전 h2·h1 유지. 경량 빌드에서 http3 설정 거부. TOML 9개와 Caddyfile 5개 문서 예제 파싱 |

### M6 당시 측정과 남은 범위

- [비교 절차와 전체 결과 경로](bench/README.md). Caddy 2.11.9의 공식 배포 체크섬과 실행 파일을 대조했다. 초기 경량 빌드, 작은 파일 전후, gzip 전후, 일정 도착률, 연결 수, 느린 수신자, TLS 및 운영 비용 원본은 `bench/results/`에 있다.
- [정식 처리량 시험](bench/results/formal.json)은 직결 1개와 서버별 3종 × 5회, 총 31개 시료를 검증했다. 동일 CPU 2개, 동시 32, HTTP/1.1 keep-alive, 예열 15초·측정 60초다. Kubio / Caddy 성공 RPS 중앙값은 고정 응답 198,626 / 90,582, 1 KiB 정적 78,621 / 39,981, 1 KiB 프록시 84,400 / 36,035다. 서버 비교 158,320,522건에서 전송 오류·타임아웃은 0이었다.
- 혼합·압축·로그 비용은 단기 비교다. gzip CPU에서 불리했다. 큰 파일 전송은 발생기 포화 징후가 있었다.
- 공인 CA 발급과 실서비스 전환은 실행하지 않았다. 기존 운영 환경이나 OS 신뢰 저장소는 변경하지 않았다. HTTP/2의 느린 부분 헤더와 윈도 업데이트가 중단된 응답에 별도 절대 시한을 적용하는 방안, 장시간 연결 메모리, 인증서 만료 알림과 복구 훈련을 배포 전에 확인한다.
- Linux 외 운영체제와 원격 CI는 미검증이다. DNS-01, PHP-FPM, 다중 인스턴스 저장소, 동적 서비스 탐색 등은 미지원이다.
