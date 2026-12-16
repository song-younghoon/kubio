# 호환 범위

## M32 Kubio 자체 HTTPS 운영 계약

[실제 TLS와 업무 수신](../bench/M32.md) · [실습](../examples/m32/README.md). 과거 기능표와 이식기 지원 범위는 유지한다.

| 항목 | 검증 완료 | 제한 |
|---|---|---|
| 인증서 관리 | 사이트별 상태, 수동 PEM 일괄 교체, HTTP/1.1·2·3 새 연결 및 기존 스트림 | 새 파일 경로는 전체 설정 교체가 필요하다. 즉시 세션 철회는 지원하지 않는다. |
| 자동 HTTPS | 로컬 CA와 Pebble 두 검증 방식, 장애 중 기존 리프 제공, 만료 거절과 복구 | 공개 발급·여러 인스턴스의 상태 공유·대체 CA는 이번 검증에서 제외했다. |
| 인증과 업무 풀 | 인증서만 바꾸는 동안 세션 위임·URI 재작성·원점별 실패 만료를 유지한다. | P17 주소 공유와 전체 설정 교체의 기존 제한을 유지한다. |

## M31 실제 주문 실패로 원점 제외

[P17 실측 범위](../bench/M31.md) · [변환 조건](migrate-cli.md#업무-원점별-정책) · [원본 기능표](m22-matrix.json). 아래 M30의 명시적 수동 정책 차단 중 전용 세션 풀에 한해 범위를 넓혔다.

- A03과 P11을 포함한 네 분산 방식에서 `fail_duration`, `max_fails`, `unhealthy_status`, `unhealthy_latency`를 조합한다. 업무 실패마다 만료하며 응답 하나가 여러 조건을 만족할 수 있다. 공유 주소는 차단하고 같은 설정 재로드 시 남은 시간은 Kubio가 보존한다.
- P15·P16의 점검 성공과 P17의 업무 복귀를 분리한다. P18의 Caddy 요청 수 제한, P19의 명시적 재시도는 계속 차단한다. 세대 및 공유 상태까지 포함하는 P17 전체 호환은 미확인이다.

## M30 인증된 업무 풀

[실제 수신과 정책 차이](../bench/M30.md) · [이식 절차](migrate-cli.md#인증된-다중-원점) · [검산 원장](../bench/results/m30/decision.json). 아래 범위는 수동 TLS의 검증된 조합에 한한다. [M22 당시 분류](m22-matrix.json)는 유지한다.

| 기능 | 변환 범위와 제한 |
|---|---|
| A03 · P01 · P03 | `--auth-input session`을 명시한 고정 인증 서버와 정적 HTTP 업무 풀. 모든 인증 주소와 업무 목록을 대조한다. DNS 별칭은 운영자가 확인한다. |
| A02 | 별도 Basic 분기는 검증된 ID 전달과 점검 없는 명시적 순환 풀을 지원한다. 세션 대상과 교집합을 허용하지 않는다. |
| P06 · P07 · P08 · P11 | 생략 시 `random`, 명시적 무작위·순환·우선·최소 진행 요청. 순환 시작점은 다르고, 이식한 최소 진행 요청 정책은 동률이면 무작위다. 같은 주소를 다른 풀과 공유하는 최소 진행 요청 구성은 차단한다. |
| P15 · P16 | 기존 직렬 점검을 사용한다. 2회 이상이면 `--probe-counting caddy-2.11.9`도 필요하다. 중첩과 복귀 시각은 보장하지 않는다. |
| P17 · P18 · P19 | 새 보호 풀에서 생략한 수동 제외와 재시도는 끈다. 명시적인 실패 창·상태별 정책·과부하 지시어·재시도는 차단한다. 네이티브 허가와 재시도 검사는 별도다. |

## M29 인증 경로 이식

[HTTPS 수신 대조](../bench/M29.md) · [진단과 제한](migrate-cli.md#인증-경로와-재작성) · [근거별 기능 ID](../bench/results/m29/decision.json). M22의 169행은 당시 기록으로 보존한다.

| 기능 | 검증 완료 | 제한 |
|---|---|---|
| R01~R05, M22 | 한 배타 그룹의 기본 정렬·명시 순서, 고정 기본 응답, 가려진 원점 표시 | 인증 단계는 내부 `route` 필수. 일반 중첩·재매칭은 차단 |
| M02~M09 | 정확·하위·ASCII 대소문자, 경로 하나를 포함한 이름 있는 AND 매처 | 비ASCII 다중 경로 및 인코딩된 슬래시는 Kubio 거절. 임의 와일드카드, 정규식·CEL 미지원 |
| U03·U04 | 고정 재작성과 쿼리 유지·전체 교체·삭제. `handle_path`는 인증 전, 명시한 접두사 제거는 승인 후 | URI 변환 한 번. 동적 값은 차단 |
| A01~A03, H01·H02 | 기존 Argon2id, 별도 bcrypt와 세션 분기, 자격 제거·요청별 신원 격리 | 수동 TLS 사이트 하나, `--auth-input session` 명시 필요. 같은 분기 복합 인증과 분기당 여러 업무 원점은 차단 |

## M28 외부 인증

[A03·H01·H02 대조 결과](../bench/M28.md) · [이식 계약](migrate-cli.md#외부-인증-이식). M22 기능표는 당시 기록을 유지한다.

| 구분 | 검증 완료 | 한계 |
|---|---|---|
| A03 서버 | 기존 URL 위임, 표 형식의 세션 GET, 승인 후 신원 전달, 거절·장애 격리 | 2xx에 사용자 필드가 필수인 정책은 인증 서버에서 강제 |
| A03 이식 | 수동 TLS 사이트 하나, 고정 검증 주소와 업무 원점, 공개 기본 분기, 명시적 `--auth-input session` | 동적 헤더·추가 인증 입력·임의 재작성·다중 대상은 차단 |
| H01·H02 | 자격 제거와 사용자·그룹 두 역할의 직접 복사·이름 변경 | 헤더 중복·상한 초과 거절. 클라이언트와 응답의 예약 이름 제거 |
| A01·A02 | M27 차등 47건과 공유 원점 5건 유지 | Basic과 위임을 한 경로에서 결합하지 않음 |

아래는 각 단계 당시 기록이다.

## M27 Basic 인증

[검증 결과](../bench/M27.md) · [이식 절차](migrate-cli.md#basic-인증과-원점-사용자-id-이식). [M22 기능표](m22-matrix.md) 원본은 유지했다.

| 기능 | 확인한 범위 | 차이 또는 미지원 |
|---|---|---|
| A01 | 기존 Argon2id 단일 계정과 스트림 12개 유지 | 네이티브 기본 realm `kubio` |
| A02 | bcrypt 생략·명시, 복수 bcrypt 또는 Argon2id, 고정 realm, 검증된 사용자 ID | 수동 TLS·고정 목록에 한정. 72바이트 초과 bcrypt는 401. 임의 템플릿과 동적 계정 미지원 |
| H01·H02 | 자격 제거 후 선택적 ID 한 개, 공개 기본 경로의 두 필드 제거 | 클라이언트 ID·밑줄 별칭과 원점 응답의 전용 헤더를 제거. Caddy의 응답 전달과 차이가 있음 |
| A03 | 기존 외부 인증 GET 위임과 거절 전달 유지 | 외부 인증 응답에서 신원 필드를 받아 전파하는 구성은 이식 차단 |

재로드 후 Kubio의 유지 연결은 새 요청부터 새 정책을 사용했다. Caddy의 해당 연결은 종료됐다. 기존 스트림은 두 서버에서 계속됐다. [후속 확인](deferred-validation.md)에 운영 검증을 남겼다.

## M26 점검 횟수 선택

[M22 원장](m22-matrix.md)의 P16 안에서 횟수 처리 범위를 넓혔다. 기능 169행과 과거 판정은 그대로다. 서버의 `health_counting`과 [이식 전 비교](migrate-cli.md#원점이-언제-다시-요청을-받을-수-있는지-비교하기)는 [실제 라우팅](../bench/M26.md)으로 대조했다.

| 조건 | 서버 | 이식 도구 |
|---|---|---|
| 횟수 생략 또는 1/1 | 기본 연속 정책 | 집계 키를 추가하지 않음 |
| 성공 또는 실패가 2~65,535회 | 기본 연속, 풀별 전환 사이 누적 선택 가능 | 기본 차단. `--probe-counting caddy-2.11.9`를 명시한 지원 풀에만 누적 적용 |
| 무효한 값·미지원 옵션·구버전 검사 거부 | 잘못된 설정을 거절하고 기존 세대 유지 | 전체 TOML 게시 차단 |

검증한 완료 순서에서만 전환이 일치했다. P15 일정과 중첩, P17 일반 요청 장애, 재로드 상속과 다른 버전은 범위 밖이다. 아래 M25는 당시 기록이다.

## M25 능동 점검 정책

[서버 설정](proxy.md) · [이식 가능 범위](migrate-cli.md) · [실제 전환과 요청 원장](../bench/M25.md)

[M22](m22-matrix.json) 기능 수 169행과 CLI의 43개 ID를 유지한다. P16의 시한 외에 다음 하위 옵션을 검증했다. P15의 예약 차이와 P17의 일반 요청 실패 정책은 유지한다. 아래 M24와 이전 판정은 당시 결과다.

| P16 옵션 | Kubio | 자동 이식 | 실제 대조 |
|---|---|---|---|
| `health_passes` | 연속 성공 | 생략·1 | 제외 후 SFSS, 2회 설정에서 Caddy 3단계·Kubio 4단계에 복귀 |
| `health_fails` | 연속 실패 | 생략·1 | FSFF, 2회 설정에서 Caddy 3단계·Kubio 4단계에 제외 |
| `health_method` | GET·HEAD | 동일 | 점검 본문 0바이트, 일반 GET·POST 독립 |
| `health_status` | 최종 200~599 또는 2xx~5xx | 동일 | 기본·200·2xx 조합 15건과 103·이동·오류 응답 확인 |
| `health_headers` | 허용 목록 8개, 이름별 정적 값 하나 | 동일 | 별도 풀·일반 요청 격리와 두 세대 확인 |

S는 성공, F는 실패다. 위 이식은 고정 HTTP 원점과 `health_uri`가 있는 검증 범위에 한한다. 80번 원점과 Host 변경, 본문·별도 주소·리다이렉트 추적은 계속 차단한다. 원본 46건과 새 HTTP 판정 33건은 각각 별개다.

## M24 점검 시한과 이식 범위

[43개 ID의 규칙](../scripts/migrate/rules.json) · [46개 계약과 별도 지연 시험](../bench/M24.md). M22 원장 169행의 `after`는 당시 판정이다. P15는 고정 GET의 실패·복귀와 간격을 다룬다. P16에서는 `health_uri`가 있는 고정 HTTP 원점의 시한만 추가로 변환한다. 두 서버 모두 2xx 헤더에서 성공하지만 점검 중첩·본문 정리·복귀 시각에는 차이가 있다. 본문·상태 매처, 전용 주소, 성공·실패 횟수 설정과 80번 원점 점검은 자동 이식을 차단한다. 사이트 34건은 자동, 인증 스트림 12건은 환경 지정 후 통과했다.

## M23 변환 범위

[도구와 사용 예](migrate-cli.md) · [변환 규칙표](../scripts/migrate/rules.json) · [실제 서버 대조](../bench/M23.md). M22의 기능 169행 중 42개 ID에 변환 조건 또는 운영 차이를 명시했다. 원본 46개 계약 가운데 12개가 환경 매핑 후 통과했다. P16이 있는 파일의 34개는 실행 전 차단했다. 서버 자체 지원과 자동 이식 가능 범위를 구분한다.

[M22.5 일반판](../bench/M22_5.md)은 기존 TOML과 아래 기능 범위를 유지한다. Rust 1.100.1과 갱신한 의존성으로 M22와 같은 Caddy 2.11.9 및 서비스 계약 46건을 다시 확인했다. 이 결과로 기능표의 미검증 행을 일치로 바꾸지 않았다.

## M22 지원 범위

[기능별 판단표](m22-matrix.md) · [기계 판독 원장](m22-matrix.json) · [실제 구성과 차등 검증](migration.md) · [측정과 한계](../bench/M22.md). M22 X는 아래 개괄표에 더해 매칭과 재작성, 공개 Host, 반복 헤더, 파일 URI 정리와 경로별 오류 응답을 선택할 수 있다. Caddy 2.11.9와의 로컬 계약 46건 통과는 특정 입력과 세 사이트 유형에 한정된다. 자동 변환 시에는 미지원·미검증 및 정책 차이가 있는 행을 별도로 검토한다.

비교판은 [Caddy 2.11.9 공식 linux amd64](https://github.com/caddyserver/caddy/releases/tag/v2.11.9)다. 목표는 운영 동작을 옮기는 것이다. Caddyfile이나 관리 API를 입력 형식으로 받지 않는다. Caddy 동작은 공식 [기능 목록](https://caddyserver.com/features), [지시어](https://caddyserver.com/docs/caddyfile/directives), [전역 옵션](https://caddyserver.com/docs/caddyfile/options)을 기준으로 하며 비교 실험이 있는 행은 별도로 표시했다.

[M21 리허설](../bench/M21.md)에서 세대 교체와 복구, 실제 쓰기의 재시도 금지와 HTTP/2·3 다중 스트림 취소를 확인했다. 기본 설정 키는 같다. 독립 호스트의 지연 검증 전까지 운영 전환은 보류한다.

[M18 통합 검사](../bench/M18.md)는 원점 선택, 헤더·본문·트레일러, 128/129 요청 경계와 취소 후 재획득을 검증했다. h2·h3는 같은 연결의 한 스트림을 취소해도 다른 응답을 유지하며 새 요청을 완료했다. h3의 장기 성능과 원점이 완전히 정지한 경우의 취소 지연은 별도 검증 대상이다.

[M16 동등성 검사](../bench/M16.md#동등성-장애와-반환-검사)는 같은 연결에서 호스트·라우트와 인증 결과를 바꿔 원점 요청과 클라이언트 응답을 대조했다. 설정 키, 재시도·전달 헤더 정책과 지원 프로토콜 범위는 유지한다.

**검증 완료**는 해당 행의 Kubio 동작을 지정한 범위에서 재현했다는 의미다. 다른 Caddy 모듈이나 모든 입력의 동등성을 보장하지 않는다. **구현 후 미검증**은 구현했지만 대상 환경에서 확인하지 못한 기능, **미구현**은 해당 동작이 없는 경우, **범위 외**는 의도적으로 제공하지 않는 인터페이스다.

아래 명령은 [README](../README.md)의 빌드와 테스트 환경 설정 후 저장소 루트에서 실행한다. `tests/이름.py`는 `python3 tests/이름.py`로 실행한다. 전체 검증 명령은 `./scripts/check.sh --pebble`이다.

| 단계·기능 | Caddy 2 | Kubio 동작과 차이 | 검증 | 상태 |
|---|---|---|---|---|
| M21 원점과 격리 | 능동·수동 점검, 재시도 | 이름 있는 풀과 대상별 허가, 업로드 실패 분리, 점검에 따른 재편입 | tests/m21_rehearsal.py, tests/m21_edges.py | 검증 완료 |
| M21 제어와 관측 | 설정 교체와 지표 | 로컬 Unix 소켓, 재검증 롤백, 종결 기준 상태군과 유예 종료. 원격 관리 API 미제공 | tests/m21_ops.py, tests/m21_drain.py, tests/m21_mux.py | 검증 완료 |
| M1 설정 검사와 실행 | adapt, validate, run | TOML check와 run. check 중 바인딩·발급·관리 디렉터리 생성 없음 | `./scripts/smoke.sh` | 검증 완료 |
| M1 정적·고정·프록시 | respond, file_server, reverse_proxy | HTTP/1.1 keep-alive, GET·HEAD·쿼리·POST. 성공 응답 핵심 헤더와 본문, 404 상태·본문을 두 서버에서 대조 | `python3 bench/run.py --output "$KUBIO_WORK/parity.json"` | 검증 완료 |
| M2 사이트와 순서 | 호스트·경로 매처와 지시어별 순서 | 정확한 호스트 우선, 한 레이블 와일드카드, 경로 선언 순서 고정. 미등록 호스트 404 | `tests/core.py` | 검증 완료 |
| M2 요청·응답 변환 | redir, rewrite, uri, header, handle_errors | 메서드·헤더·쿼리 AND, 기본 308, 접두사 제거, 고정 재작성, 헤더 교체·제거와 상태별 오류 본문. 플레이스홀더 없음 | `tests/core.py` | 검증 완료 |
| M2 인증 | basic_auth, forward_auth | Argon2id 한 계정 또는 GET 위임. 거절 시 서비스 백엔드 호출 0건. 인증 서버 응답 헤더 복사 설정 없음 | `tests/core.py` | 검증 완료 |
| M2 [정적 서비스](https://caddyserver.com/docs/caddyfile/directives/file_server) | 인덱스, 조건부 요청, 범위, try_files | 단일 범위, 인덱스와 SPA 대체 경로 지원. 디렉터리 목록 없음. 내부 심볼릭 링크도 거절 | `tests/files.py` | 검증 완료 |
| M2 [압축](https://caddyserver.com/docs/caddyfile/directives/encode) | zstd·gzip과 사전 압축 | 인코딩별 검증자, Vary, 단일 범위와 중복 압축 방지. 코덱 프로그램 옵션은 없음 | `tests/files.py`, `bench/operations.py --check` | 검증 완료 |
| M3 [프록시](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy) | 풀, 분산, 능동·수동 점검 | round_robin·least_conn. 후자는 활성 요청 수로 비교. 재시도 기본 0, POST 재시도 없음. 임의 클라이언트 주소 헤더 제거 | `tests/proxy.py`, `cargo test --locked` | 검증 완료 |
| M3 전송·복구 | WebSocket, SSE, 스트리밍 | HTTP/1.1 Upgrade와 양방향 전달, 느린 수신·취소·초과 부하 후 회복. HTTP/2 확장 CONNECT 없음 | `tests/proxy.py` | 검증 완료 |
| M4 수동·로컬 TLS | 수동 파일, 로컬 CA, SNI, ALPN | PEM 키·인증서 검증, SNI 필수, 로컬 루트 수동 등록. 예약 DNS 이름은 로컬 발급 | `tests/tls.py --h2` | 검증 완료 |
| M4 h2·gRPC | HTTPS 또는 h2c 전송 | TLS 수신, 업스트림 ALPN 또는 명시적 h2c. gRPC 양방향과 트레일러, 신뢰되지 않은 CA 및 이름 불일치 거절 | `tests/proxy_grpc.py` | 검증 완료 |
| M4 [자동 HTTPS](https://caddyserver.com/docs/automatic-https) | ACME 주문·갱신·HTTPS 이동 | 격리된 Pebble에서 HTTP-01과 TLS-ALPN-01 각각 발급·재시작·재로드·갱신·실패 시 기존 인증서 보존 검증. 자동 대체 발급 기관 없음 | `tests/tls.py --h2 --pebble` | 검증 완료 |
| M4 공인 CA | 여러 발급 기관 지원 | 공개 DNS는 Let's Encrypt. 실도메인 소유권과 외부 도달성 필요 | 실제 공개 발급 미실행 | 구현 후 미검증 |
| M5 [재로드](https://caddyserver.com/docs/api) | 설정 API와 graceful reload | 전용 Unix 소켓 CLI, 오류 시 이전 설정 보존. keep-alive의 다음 요청과 새 h2·h3 스트림에 새 규칙 적용. 자원 한도 변경은 재시작 | `tests/reload.py`, `tests/tls.py --h2`, `tests/http3.py` | 검증 완료 |
| M5 관측 | 로그와 Prometheus | 선택적 JSON 로그, 로컬 CLI의 JSON과 Prometheus 텍스트. 별도 수집기 필요 | `tests/reload.py`, `tests/core.py` | 검증 완료 |
| M6 QUIC | HTTP/3와 Alt-Svc | 기본 빌드에서 명시적으로 활성화. 바인딩 실패 시 재로드 거절. UDP 미사용 시 H2와 H1 유지 | `KUBIO_LEAN="$KUBIO_WORK/kubio-lean" python3 tests/http3.py` | 검증 완료 |
| M6 이전 예제 | Caddyfile | 다섯 구성의 양쪽 파서 검사. 실제 트래픽 전환은 별도 | `tests/docs.py` | 검증 완료 |
| M7 수신 TLS 1.3 | 같은 OpenSSL 클라이언트로 X25519MLKEM768 협상 | 기존 클래식 그룹 유지, 수신 TLS·QUIC 설정에 하이브리드 그룹 추가. HTTP/1.1에서 실제 그룹과 재개 여부 관측 | [TLS 계측](../bench/tls_bench.md), `tests/tls.py --h2 --pebble`, `tests/http3.py` | 검증 완료 |
| 추가 기능 | PHP-FPM, 모듈 기반 DNS-01, 클러스터 저장소, 동적 업스트림, 신뢰 프록시, 세부 관리 API | 미지원 키는 시작 전에 거절 | 설정 참조 확인 | 미구현 |
| 문법·확장 | Caddyfile, 관리 JSON, 서드파티 모듈 | TOML 하나만 지원. 스크립트·WASM·플러그인 실행 없음 | 설계 결정 참조 | 범위 외 |

## 배포 시 확인할 경계

- [프록시의 Host와 재시도](proxy.md), [파일 접근과 압축 정책](files.md), [재로드 가능 필드](config.md)를 기존 설정과 대조한다. 정책에 따라 인증 자료나 원문 쿼리를 전달하는 백엔드는 별도로 감사한다.
- API 응답은 상태·헤더·본문을 함께 확인한다. 클라이언트가 보는 결과를 비교하며 Date, Server, Via 같은 구현별 헤더와 ETag 문자열 자체는 동등성 기준에서 제외한다.
- 다른 OS, 실도메인 DNS, 공인 CA, 장기 운영과 실제 서비스 장애 전환은 검증하지 않았다. 전환 전 [이전 및 복귀 절차](migration.md)를 점검한다.
