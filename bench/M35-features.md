# M35 · 서비스별 도입 조건

[종합 판정](M35.md) · [기계 판독 원장](results/m35/features.json) · [운영 절차](../docs/operations.md) · [설정 이식 범위](../docs/migrate-cli.md)

표의 한 행은 운영자가 수행할 한 가지 작업이다. 제품 열은 네이티브 구성의 지원 범위이며 이식 도구 절에서는 해당 작업의 지원 범위다. 이식 열의 ‘조건부’는 검증한 구문과 배치만, ‘명시 선택’은 인증 입력이나 점검 횟수 정책 등을 사용자가 지정한 경우만 허용한다. ‘해당 없음’은 별도 운영 절차 또는 런타임 동작이다. 차단된 구성의 정책을 생략해 이식하지 않는다.

확인 시점은 사례에 붙는다. 이번 실서버 확인에는 첫 실행과 개별 회귀, 통합 주문 서비스가 포함된다. 단위 확인에는 서버 내부 규칙과 이식기 오프라인 시험이 들어간다. 과거 실측은 원래의 환경과 입력에 한정된다. 이식 열은 별도 언급이 없으면 현재 [지원 문서](../docs/migrate-cli.md)와 [변환 규칙](../scripts/migrate/rules.json)을 따른다. P0은 도입 전 반드시 확인할 경계, P1은 적용 서비스가 필요한지 검토할 항목이다.

마지막 열은 [M22의 169개 기능](../docs/m22-matrix.md)과 연결되는 ID다. 같은 ID의 일부만 적용되거나 이후 변경된 항목도 있다. 당시 [46개 계약](../docs/m22-matrix.json)의 결과를 이번 실행 수에 더하지 않았다. 한 시험으로 여러 사례를 확인하므로 행 수를 통과율로 해석할 수 없다.

## 처음 실행하며 확인한 조건

- [README](../README.md#첫-실행)의 설치 절차에서 빌드에는 Rust 1.100.1, C 컴파일러와 CMake가 필요했다. 스모크 시험은 Python 3, 직접 요청은 curl을 쓴다. 첫 HTTP 사이트 자체는 일반판 또는 HTTP/3 제외판 하나, TOML 한 개와 정적 HTML 한 개로 실행했다. 기동 전 검사와 기동은 `check`와 `run` 두 명령이다. 전체 예에서는 실행 중인 프로세스에 `status`, `reload`, `metrics`, `stop` 네 명령을 보냈다.
- [첫 시험](results/m35/first.json)에서 검사기가 설정의 절대 경로를 표시했는데 시험 도구가 상대 경로를 기대했다. [다음 시험](results/m35/first-2/first.json)에서는 HTTP 두 판이 모두 성공했고 로컬 HTTPS 예제의 8080 포트가 점유돼 중단했다. 예제와 운영 서비스를 건드리지 않고 Bubblewrap으로 별도 네트워크를 만들어 [재검증](results/m35/first-3/first.json)했다. 일반 사용자는 충돌하는 예제 포트와 요청 주소를 함께 바꿀 수 있다.
- [첫 HTTPS](../docs/tls.md#로컬-시작)는 실행 파일 한 개와 TOML 한 개를 사용한다. 서버가 쓸 수 있는 상태 디렉터리와 두 포트가 필요하다. 리디렉트와 HTTP 예외, 발급한 로컬 루트로 검증한 HTTPS 응답을 확인했다. OS 신뢰 저장소는 그대로 유지했다.
- [기능 회귀](m35_first.py) 중 `tests/core.py`는 두 기능 구성에서 Cargo가 통합 시험용으로 만든 디버그판을 실행했다. 첫 실행의 직접 명령과 TLS·HTTP/3·프록시·gRPC·파일·재로드 개별 시험은 release를 썼다. 여섯 개별 시험은 분리된 서비스에서 병행했다.
- [통합 서비스](results/m35/service.json)에서 같은 일반판·설정에 함께 둔 기능은 근거 열에 [계약명](results/m35/service.plan.json)을 적었다. 계약명은 사례의 일부와 연결되며 별도 판정은 [검산기](../examples/m35/replay.py)로 확인한다.

## 설치·첫 실행

| 사례 | 제품 | 이식 | 확인 시점과 근거 | 적용 제한 | 사용자 영향·조치 | M22 |
|---|---|---|---|---|---|---|
| I01 P1 · 깨끗한 사본에서 일반판으로 첫 HTTP 사이트 열기 | 지원 | 해당 없음 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [smoke.sh](../scripts/smoke.sh) [hello.toml](../examples/hello.toml) | Linux x86_64, 문서의 고정 포트 18080 | 포트가 사용 중이면 설정 변경 후 다시 검사 | — |
| I02 P1 · HTTP/3 제외판으로 같은 사이트 열기 | 지원 | 해당 없음 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [http3.py](../tests/http3.py) | http3=true 검사 거절 | UDP가 필요한 사이트는 일반판 선택 | L14 |
| I03 P0 · 구성 오류와 비밀값 노출을 기동 전 차단 | 지원 | 해당 없음 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [core.py](../tests/core.py) | check는 포트와 원점 도달성 미확인 | 실제 기동 전 포트와 연결 권한 별도 확인 | S08 |
| I04 P1 · 상태·지표 조회 후 정상 종료 | 지원 | 해당 없음 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [hello.toml](../examples/hello.toml) [reload.py](../tests/reload.py) | 설정 경로와 소켓 소유권 일치 필요 | 다른 경로로 복사한 설정에서 제어 불가 | O07, O13 |
| I05 P1 · 로컬 루트로 첫 HTTPS 사이트 검증 | 지원 | 차단 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [tls.md](../docs/tls.md) | localhost와 개별 루트 지정 | 공개 발급 실적으로 사용할 수 없음 | L03, L19 |

## 정적 웹

| 사례 | 제품 | 이식 | 확인 시점과 근거 | 적용 제한 | 사용자 영향·조치 | M22 |
|---|---|---|---|---|---|---|
| W01 P0 · SPA 하위 주소와 API 오류 분리 | 지원 | 조건부 | 이번 실서버 확인 · [service.json](../bench/results/m35/service.json) [files.md](../docs/files.md) · Files | API를 먼저 선언하고 고정 대체 파일 사용 | 잘못된 순서면 누락된 API가 HTML을 받을 수 있음 | R03, F04, H09 |
| W02 P1 · 인덱스·MIME·GET과 HEAD 제공 | 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [files.py](../tests/files.py) [service.json](../bench/results/m35/service.json) · Static | 디렉터리별 인덱스 이름 하나 | 미등록 확장자는 application/octet-stream | F01, F02, F03 |
| W03 P1 · ETag와 수정 시각으로 캐시 재검증 | 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [files.py](../tests/files.py) [service.json](../bench/results/m35/service.json) · Static | 표현마다 검증자 구분 | 배포·압축 변경 후 캐시를 다시 검증 | F08 |
| W04 P1 · 단일 바이트 구간과 조건부 다운로드 | 제한 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [files.py](../tests/files.py) [service.json](../bench/results/m35/service.json) · Static | 206·416과 If-Range 지원, 다중 구간 무시 | 여러 구간을 요청하면 전체 파일을 받을 수 있음 | F07, F09 |
| W05 P1 · gzip·zstd 협상과 사전 압축 제공 | 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [files.py](../tests/files.py) [files.md](../docs/files.md) [service.json](../bench/results/m35/service.json) · Static | 사전 압축 파일의 내용 일치 여부는 게시자가 확인 | 수정 시각과 원본 무결성을 배포 때 함께 확인 | E01, E02, E03 |
| W06 P0 · 루트 이탈과 심볼릭 링크 접근 거절 | 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [files.py](../tests/files.py) [files.md](../docs/files.md) [service.json](../bench/results/m35/service.json) · Files | Linux openat2 필요, 루트 내 링크도 거절 | 공개 파일만 별도 디렉터리에 배치 | F12 |
| W07 P0 · 혼합 디렉터리에서 숨김 패턴 지정 | 미지원 | 차단 | 코드·문서 확인 · [files.md](../docs/files.md) [files.rs](../src/files.rs) | 일반 숨김 파일과 하드 링크를 자동으로 거르지 않음 | 설정·키와 공개 자료를 같은 루트에 두지 말 것 | F11 |

## 라우팅·프록시

| 사례 | 제품 | 이식 | 확인 시점과 근거 | 적용 제한 | 사용자 영향·조치 | M22 |
|---|---|---|---|---|---|---|
| R01 P0 · 정확한 호스트와 한 단계 와일드카드 선택 | 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [core.py](../tests/core.py) [tls.py](../tests/tls.py) [service.json](../bench/results/m35/service.json) · Isolation | 미등록 호스트에 기본 사이트 배정 없음 | 호스트 목록과 SNI 일치 여부 확인 | S01, S02, L02 |
| R02 P0 · 경로 우선순위와 메서드·헤더·쿼리 조합 | 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [core.py](../tests/core.py) [config.md](../docs/config.md) | 선언 순서 첫 일치, 각 조건은 AND | 보호 분기를 기본 응답 앞에 배치 | M02, M06, M07, M08, M09, M22 |
| R03 P0 · 접두사 제거와 쿼리 보존·고정 경로 변경 | 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [core.py](../tests/core.py) [service.json](../bench/results/m35/service.json) · Rewrite | 동적 치환이나 재매칭 없음 | 승인 시점 URI와 업무 URI를 따로 대조 | R04, U04 |
| R04 P1 · 고정 쿼리 교체와 질의가 있는 이동 | 지원 | 조건부 | 과거 실측 · [sites.json](../bench/results/m22/sites.json) [config.md](../docs/config.md) | 고정 문자열 단위의 쿼리 교체 | 개별 값 변환은 원점에 위임 | U01, U03, U05 |
| R05 P0 · 원점 요청과 클라이언트 응답 헤더 편집 | 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [core.py](../tests/core.py) [proxy.py](../tests/proxy.py) [service.json](../bench/results/m35/service.json) · Rewrite | 연결·프레이밍 필드 제한 | 지정한 헤더를 실제 원점에서 확인 | H01, H02, H03 |
| R06 P0 · 업스트림 유휴 연결과 전달 주소 관리 | 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [proxy.py](../tests/proxy.py) [proxy.md](../docs/proxy.md) | 클라이언트가 준 전달 주소 제거 | 실제 연결 상대만 주소 근거로 삼음 | P04, T05 |
| R07 P0 · 신뢰할 전단 프록시 범위와 실제 사용자 IP 정책 | 미지원 | 차단 | 코드·문서 확인 · [proxy.md](../docs/proxy.md) [wire.rs](../src/proxy/wire.rs) | 신뢰 CIDR 지정 불가 | CDN 뒤의 감사·주소별 접근 제어는 별도 설계 | M11, P05 |
| R08 P1 · 정규식 경로와 표현식에 따른 분기 | 미지원 | 차단 | 코드·문서 확인 · [config.md](../docs/config.md) [route.rs](../src/route.rs) | 정확·접두사 조건과 고정 재작성 사용 | 동적 라우팅 규칙은 재설계 필요 | M13, M16 |
| R09 P1 · PHP-FPM으로 직접 요청 전달 | 미지원 | 차단 | 코드·문서 확인 · [compatibility.md](../docs/compatibility.md) [transport.rs](../src/proxy/transport.rs) | FastCGI 전송 없음 | 별도 HTTP 게이트웨이 필요 | P23 |

## 인증·격리

| 사례 | 제품 | 이식 | 확인 시점과 근거 | 적용 제한 | 사용자 영향·조치 | M22 |
|---|---|---|---|---|---|---|
| A01 P0 · 기존 단일 Argon2id로 승인과 거절 | 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [core.py](../tests/core.py) [config.md](../docs/config.md) | 자격 제거 후 승인된 요청만 전달 | 기존 설정을 유지하되 실제 배포는 TLS 사용 | A01 |
| A02 P0 · 여러 Basic 계정과 검증한 사용자 ID 전달 | 제한 지원 | 조건부 | 과거 실측 · [M27.md](../bench/M27.md) [config.md](../docs/config.md) | TLS 전용 목록, 한 목록에 한 알고리즘, bcrypt 72바이트 이하 | 다중 사용자 연결과 교체 후 철회 절차 확인 | A02, H02 |
| A03 P0 · 인증 계산 취소 후 작업 허가 반환 | 지원 | 해당 없음 | 이번 단위 확인 · [verification.txt](../bench/results/m35/verification.txt) [basic.rs](../src/route/basic.rs) | 프로세스 전체 두 작업, 취소해도 계산 종료까지 점유 | 로그인 폭주 시 503과 인증 오류 401을 구분 | A02 |
| A04 P0 · 외부 세션 승인 뒤 사용자와 그룹 전달 | 제한 지원 | 명시 선택 | 이번 실서버 확인 · [service.json](../bench/results/m35/service.json) [config.md](../docs/config.md) [forward.rs](../src/route/forward.rs) · Session, Identity, Post | 2xx면 승인, 신원 필드 누락 자체는 거절 사유가 아님 | 필수 신원은 인증기에서 강제하고 원점 직접 접근 제한 | A03, H02 |
| A05 P0 · 거절·인증기 장애에서 업무 원점 보호 | 지원 | 명시 선택 | 이번 실서버 확인 · [service.json](../bench/results/m35/service.json) [config.md](../docs/config.md) · Refusal, AuthFault | 검증 경로가 단일 고정 주소에 의존 | 인증기 장애 시 업무 서비스 가용성도 저하 | A03 |
| A06 P0 · 인증 응답 대기 중 취소와 허가 반환 | 지원 | 명시 선택 | 과거 실측 · [M28.md](../bench/M28.md) [m28_faults.py](../tests/m28_faults.py) | 일반 인증 처리와 업무 허가 분리 | 인증이 늦으면 인증 풀 포화와 업무 장애를 구별 | A03 |
| A07 P0 · 공개 경로와 세션 전용 API 분리 | 지원 | 명시 선택 | 이번 실서버 확인 · [service.json](../bench/results/m35/service.json) [config.md](../docs/config.md) · Public, Session | 공개 분기의 자격 제거는 별도로 설정 | 공개 경로에서 업무 원점의 신원 정책 우회 금지 | R03, A03 |
| A08 P0 · 이미 열린 스트림의 계정 즉시 철회 | 미지원 | 해당 없음 | 코드·문서 확인 · [operations.md](../docs/operations.md) [route.rs](../src/route.rs) | 수립된 스트림에 메시지별 재인증 없음 | 원점에서 세션·스트림을 종료해야 함 | A02, A03, O10 |

## 가용성

| 사례 | 제품 | 이식 | 확인 시점과 근거 | 적용 제한 | 사용자 영향·조치 | M22 |
|---|---|---|---|---|---|---|
| B01 P0 · 라운드 로빈 분산과 전체 장애 시 503 | 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [proxy.py](../tests/proxy.py) | 대상이 포화되면 선택에서 건너뜀 | 원점 수신과 프록시 오류를 함께 확인 | P06 |
| B02 P1 · 무작위와 최소 진행 요청 우선 분산 | 지원 | 명시 선택 | 과거 실측 · [M30.md](../bench/M30.md) [proxy.md](../docs/proxy.md) | least_conn은 요청 수 기준, 스트림도 점유 | 연결 수만으로 예상 분포를 추정하지 말 것 | P07, P08 |
| B03 P0 · 능동 점검으로 제외 후 재편입 | 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [proxy.py](../tests/proxy.py) [proxy.md](../docs/proxy.md) | 대상별 직렬, 완료 후 간격 적용 | 복귀 시각은 실제 점검 완료 시각에 의존 | P15 |
| B04 P1 · 점검 결과의 연속 또는 누적 판정 | 제한 지원 | 명시 선택 | 이번 단위 확인 · [verification.txt](../bench/results/m35/verification.txt) [probe.rs](../src/proxy/probe.rs) [M26.md](../bench/M26.md) | 기본 연속, 명시 시 전환 사이 누적, 본문 조건 없음 | 집계 정책과 점검 순서에 따라 제외 시점이 달라짐 | P16 |
| B05 P0 · 점검 성공 중에도 업무 503으로 B 전환과 A 복귀 | 지원 | 명시 선택 | 이번 실서버 확인 · [service.json](../bench/results/m35/service.json) [proxy.md](../docs/proxy.md) [passive.rs](../src/proxy/passive.rs) · Passive, Expiry | 각 실패가 따로 만료, 전환을 일으킨 요청은 재생하지 않음 | 사용자 실패와 대기 원점의 다음 성공을 분리해 기록 | P11, P17 |
| B06 P0 · 포화 거절과 응답 종료 후 허가 재사용 | 지원 | 차단 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [proxy.py](../tests/proxy.py) | 시험은 허가 한 개, 기본 대기 0 | 긴 스트림이 허가를 점유하므로 서비스별 한도 조정 | P18 |
| B07 P1 · 대기 중 실패 만료에 따른 재선택 | 제한 지원 | 차단 | 이번 단위 확인 · [verification.txt](../bench/results/m35/verification.txt) [passive.rs](../src/proxy/passive.rs) [proxy.md](../docs/proxy.md) | 큐는 명시적으로 활성화하고 FIFO 보장 없음 | 큐 시간과 머무는 요청 수를 제한 | P18 |
| B08 P0 · 헤더 지연과 본문 정체의 시한 적용 | 지원 | 차단 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [proxy.py](../tests/proxy.py) | 시작 후에는 응답 교체가 어려워 본문이 끊길 수 있음 | 상태와 콘텐츠 길이를 함께 검증 | T06 |
| B09 P0 · 응답 전 단절 시 주문의 중복 방지 | 지원 | 차단 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [proxy.py](../tests/proxy.py) [proxy.md](../docs/proxy.md) [service.json](../bench/results/m35/service.json) · Indeterminate, Post | POST 재전송 금지, 원점 처리 결과는 미확정 | 주문 ID로 업무 원장 조회 후 조치 | P19 |
| B10 P1 · 변동하는 원점 목록의 자동 탐색 | 미지원 | 차단 | 코드·문서 확인 · [compatibility.md](../docs/compatibility.md) [proxy.rs](../src/proxy.rs) | 고정 대상만 선언 | 원점 목록 변경은 유효한 설정으로 재로드 | P20 |
| B11 P1 · 사용자별 고정 세션으로 분산 | 미지원 | 차단 | 코드·문서 확인 · [proxy.md](../docs/proxy.md) [proxy.rs](../src/proxy.rs) | 쿠키·사용자별 고정 기능 없음 | 원점별 로컬 세션을 공유 저장소로 분리 | P12, P13, P14 |

## 연결·전송

| 사례 | 제품 | 이식 | 확인 시점과 근거 | 적용 제한 | 사용자 영향·조치 | M22 |
|---|---|---|---|---|---|---|
| T01 P0 · 같은 HTTPS 포트에서 HTTP/1.1과 h2 협상 | 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [http3.py](../tests/http3.py) [tls.py](../tests/tls.py) | 인증서와 SNI 검증 필요 | 재로드 후 기존 연결의 다음 스트림 확인 | L13 |
| T02 P1 · QUIC에서 h3 협상과 UDP 설정 해제 후 h2·HTTP/1.1 사용 | 지원 | 차단 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [http3.py](../tests/http3.py) | 일반판에서 명시적으로 켬, 클라이언트의 자동 전환 시간은 미측정 | UDP 바인딩과 광고 상태를 별도로 점검 | L14 |
| T03 P1 · SSE 첫 데이터와 스트림 유지 | 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [proxy.py](../tests/proxy.py) [service.json](../bench/results/m35/service.json) · Streaming | 일반 요청과 같은 허가를 소비 | 본문 유휴 시한보다 자주 데이터를 보내야 함 | T09 |
| T04 P1 · HTTP/1.1 WebSocket 업그레이드와 양방향 전송 | 제한 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [proxy.py](../tests/proxy.py) [compatibility.md](../docs/compatibility.md) | 확장 CONNECT 미지원, 재로드 후 종료 유예 | 클라이언트 재연결 필요 | T10, T12 |
| T05 P0 · gRPC 양방향 스트림과 트레일러·원점 신뢰 검증 | 지원 | 조건부 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [proxy_grpc.py](../tests/proxy_grpc.py) | 명시한 h2c 또는 서버 이름을 검증한 TLS h2 | 신뢰 루트나 SAN이 맞지 않으면 원점 요청 실패 | T01, T11 |
| T06 P0 · 대형 업로드와 느린 수신·중도 취소 | 지원 | 해당 없음 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [proxy.py](../tests/proxy.py) | 32 MiB 단기 전송, 장기 정체 미검증 | 취소 이후 원점 종료와 허가 회수 확인 | H11, H13 |
| T07 P1 · h2·h3 병렬 스트림 중 하나만 취소 | 지원 | 해당 없음 | 과거 실측 · [M21.md](../bench/M21.md) [m21_mux.py](../tests/m21_mux.py) | 멈춘 원점의 장기 취소 지연 미검증 | 클라이언트 취소 후 다른 스트림 유지 확인 | T09, L14 |
| T08 P1 · 원점까지 HTTP/3으로 프록시 | 미지원 | 차단 | 코드·문서 확인 · [proxy.md](../docs/proxy.md) [transport.rs](../src/proxy/transport.rs) | h3는 수신 측만 지원 | 원점에는 HTTP/1.1 또는 h2 필요 | T13 |

## 인증서

| 사례 | 제품 | 이식 | 확인 시점과 근거 | 적용 제한 | 사용자 영향·조치 | M22 |
|---|---|---|---|---|---|---|
| C01 P0 · 수동 인증서 교체와 별도 SNI 유지 | 지원 | 조건부 | 이번 실서버 확인 · [service.json](../bench/results/m35/service.json) [tls.md](../docs/tls.md) · Rotation, Isolation | 새 인증서는 새 연결에 적용, 파일 경로 변경은 전체 재로드 | 기존 스트림과 새 피어 지문을 각각 확인 | L01, L02 |
| C02 P0 · 격리 CA에서 발급·갱신과 장애 복구 | 제한 지원 | 차단 | 과거 실측 · [M34.md](../bench/M34.md) [auto.json](../bench/results/m34/auto-2/auto.json) | 재시도 중 만료 가능, 보조 CA 자동 전환 없음 | 현재 상태와 새 연결을 함께 검증 | L05, L10 |
| C03 P0 · 공개 도메인의 실제 공인 발급과 자동 갱신 | 미확정 | 차단 | 미검증 · [tls.md](../docs/tls.md) [deferred-validation.md](../docs/deferred-validation.md) | 제품 경로는 있으나 외부 발급 미실행 | DNS와 외부 도달성·정책 검증 전 전환 보류 | L05, L20 |
| C04 P1 · DNS-01로 공개 와일드카드 자동 발급 | 미지원 | 차단 | 코드·문서 확인 · [tls.md](../docs/tls.md) [tls.rs](../src/tls.rs) | DNS 공급자 통합 없음 | 와일드카드 인증서를 수동으로 준비 | Z02 |
| C05 P0 · 여러 인스턴스에서 발급 저장소 공유 | 미지원 | 해당 없음 | 코드·문서 확인 · [tls.md](../docs/tls.md) [compatibility.md](../docs/compatibility.md) | 분산 저장·락 지원 없음 | 복제 시 발급 주체와 상태 백업을 별도 설계 | L10 |
| C06 P0 · 요청한 클라이언트의 인증서로 접근 통제 | 미지원 | 차단 | 코드·문서 확인 · [tls.rs](../src/tls.rs) [config.md](../docs/config.md) | 수신 mTLS 정책 없음 | 클라이언트 인증서가 필수인 사이트는 전환 보류 | L08 |
| C07 P1 · 현재 인증서 위험과 최근 해제 원인 조회 | 지원 | 해당 없음 | 과거 실측 · [M34.md](../bench/M34.md) [operations.md](../docs/operations.md) | 소유자 소켓, 전역 최근 256건, 재시작 시 초기화 | 공백 뒤에는 누락된 이름을 복원할 수 없음 | O09 |
| C08 P1 · 수집 사이의 위험 진입과 관측 공백 구분 | 제한 지원 | 해당 없음 | 과거 실측 · [monitor.json](../bench/results/m34/monitor/monitor.json) [README.md](../examples/m34/monitor/README.md) | 별도 로컬 수집기, 외부 알림 전달 미검증 | 현재값과 최근 사건·수집 실패 경보를 구분 | O07, O09 |

## 운영·복구

| 사례 | 제품 | 이식 | 확인 시점과 근거 | 적용 제한 | 사용자 영향·조치 | M22 |
|---|---|---|---|---|---|---|
| O01 P1 · 구조화 접근 로그와 소유자용 지표 | 지원 | 해당 없음 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [reload.py](../tests/reload.py) [operations.md](../docs/operations.md) | 로그는 유한 버퍼, 로컬 소켓의 지표는 별도 수집 필요 | 로그 누락 누계와 상태를 같이 확인 | O01, O07 |
| O02 P0 · 유효한 재로드 중 기존 응답과 새 요청 분리 | 지원 | 해당 없음 | 이번 실서버 확인 · [first.json](../bench/results/m35/first-3/first.json) [reload.py](../tests/reload.py) [tls.py](../tests/tls.py) [service.json](../bench/results/m35/service.json) · Reload | 기존 응답은 이전 세대, 한도 변경은 재시작 필요 | 진행 중 요청을 구 설정 제거 전에 확인 | O10, O14 |
| O03 P0 · 무효 변경 거절 후 마지막 정상 설정으로 원복 | 지원 | 해당 없음 | 이번 실서버 확인 · [service.json](../bench/results/m35/service.json) [operations.md](../docs/operations.md) · Invalid, Rollback | 정상 파일을 직접 보관하고 다시 적용 | 제품 재시작이 필요한 변경과 구분 | O10, O11 |
| O04 P0 · 장애 해소 후 대기·허가·은퇴 세대와 메모리 관찰 | 제한 지원 | 해당 없음 | 이번 실서버 확인 · [service.json](../bench/results/m35/service.json) [operations.md](../docs/operations.md) · Drain | 짧은 루프백 관찰만 수행 | PSS 잔류만으로 장기 누수 결론을 내릴 수 없음 | O10, O13 |
| O05 P1 · 소켓 이외의 원격 관리 API로 구성 배포 | 미지원 | 해당 없음 | 코드·문서 확인 · [admin.rs](../src/server/admin.rs) [operations.md](../docs/operations.md) | 소유자 Unix 소켓만 제공 | 호스트별 접근 권한과 구성 관리 절차 필요 | O11, O12 |
| O06 P0 · 독립 장비의 서비스 수용량과 지연 목표 충족 | 미확정 | 해당 없음 | 미검증 · [M22_5.md](../bench/M22_5.md) [deferred-validation.md](../docs/deferred-validation.md) | 분리 호스트 실측과 장기 검증 미실행 | 고정 부하 p99와 동시성 128 위험 해소 전 전환 보류 | — |

## 이식 도구

| 사례 | 제품 | 이식 | 확인 시점과 근거 | 적용 제한 | 사용자 영향·조치 | M22 |
|---|---|---|---|---|---|---|
| X01 P1 · 검증한 정적 웹·API·다중 호스트 입력을 TOML로 변환 | 제한 지원 | 조건부 | 과거 실측 · [M26.md](../bench/M26.md) [migrate-cli.md](../docs/migrate-cli.md) | 과거 사이트 34건 자동, 스트림 12건 리스너 매핑 | 새 서비스는 생성 후 계약을 다시 확인 | S08, R03, A01 |
| X02 P0 · 인증 분기·원점 풀·업무 제외를 선택해 변환 | 제한 지원 | 명시 선택 | 이번 단위 확인 · [verification.txt](../bench/results/m35/verification.txt) [test_migrate_session.py](../tests/test_migrate_session.py) [test_migrate_window.py](../tests/test_migrate_window.py) | 전용 세션 풀과 고정 원점, 선택 인자 필요 | 지원하지 않는 조합은 전체 게시를 중단 | A03, P17 |
| X03 P1 · 점검 횟수 정책을 비교한 뒤 변환 | 제한 지원 | 명시 선택 | 이번 단위 확인 · [verification.txt](../bench/results/m35/verification.txt) [test_migrate_counting.py](../tests/test_migrate_counting.py) | 임계값 2 이상은 명시 선택, 예약 방식은 다름 | 실제 복귀 시점은 별도 확인 | P16 |
| X04 P0 · 설정 사전 검사와 이식기의 파일 보호 | 지원 | 지원 | 이번 단위 확인 · [verification.txt](../bench/results/m35/verification.txt) [test_migrate_io.py](../tests/test_migrate_io.py) [migrate-cli.md](../docs/migrate-cli.md) | 파일 전체 단위 차단, 허용 범위도 실제 검사기 필요 | 기존 파일을 덮어쓰지 않고 새 경로로 재시도 | S08 |
| X05 P1 · 외부 파일과 환경 변수로 확장한 구성을 자동 전개 | 미지원 | 차단 | 코드·문서 확인 · [migrate-cli.md](../docs/migrate-cli.md) [routes.py](../scripts/migrate/routes.py) | import·snippet·자동 변수 확장 없음 | 신뢰할 수 있는 단일 입력으로 재구성 | S06, S10 |
