# HTTPS 운영과 검증

## 키 교환

서버의 수신 TLS 정책에 X25519MLKEM768이 포함된다. 기존 클라이언트는 공통으로 지원하는 클래식 그룹을 사용할 수 있다. 인증서나 프록시의 업스트림 CA 설정을 바꿀 필요는 없다. 클라이언트의 제안에 따라 실제 선택 그룹과 추가 왕복 여부가 다르다. [M7 비교](../bench/M7.md)에서 TLS 1.3과 HTTP/1.1을 함께 검증했다.

## 로컬 시작

다음 설정을 `local.toml`에 저장한다. 설정 파일이 있는 디렉터리에 서버 계정의 쓰기 권한이 필요하다. 8080 또는 8443을 다른 서비스가 사용 중이면 빈 비특권 포트를 선택해 리스너와 아래 curl 주소에 함께 적용한다. `check`는 포트를 점유하지 않는다. 로컬 빌드 후에는 두 터미널에서 같은 `kubio` 실행 파일을 사용한다. PATH에 설치하지 않았다면 아래 명령에서 `kubio`를 빌드한 실행 파일의 절대 경로로 바꾼다.

```toml
[server]
http_listen = "127.0.0.1:8080"
https_listen = "127.0.0.1:8443"

[[site]]
host = "localhost"
http_exceptions = ["/health"]

[[site.route]]
respond = { status = 200, body = "ok" }
```

```sh
kubio check -c local.toml
kubio run -c local.toml
```

다른 터미널에서 리다이렉트와 로컬 신뢰 체인을 검증한다.

```sh
curl -i http://localhost:8080/
curl -i http://localhost:8080/health
curl --cacert .kubio/tls/root.pem https://localhost:8443/
kubio status -c local.toml
kubio stop -c local.toml
```

기본값은 HTTP 308이며 경로와 쿼리를 유지한다. `site.http_exceptions`의 기본값은 빈 배열이다. 배열에 명시한 **정확한 경로**는 HTTP로도 처리한다. 인증 정보가 오가는 경로를 포함하지 않도록 주의한다.

OS 신뢰 저장소는 바꾸지 않는다. 로컬 신뢰 등록이 필요하면 테스트 전용 브라우저 프로필의 인증 기관 목록에 `root.pem`만 가져오고 테스트가 끝나면 삭제한다. 이 CA의 개인 키를 얻은 사람은 해당 프로필이 신뢰하는 임의의 인증서를 발급할 수 있다. `root-key.pem`과 인증서 묶음은 절대 배포하지 않는다.

## 정책과 경계

| 설정 | 동작 |
| --- | --- |
| `site.tls` 생략 또는 `"auto"` | 정확한 공개 DNS 이름은 Let's Encrypt 프로덕션 ACME. 단일 레이블과 아래 로컬·예약 이름은 로컬 CA 사용 |
| `site.tls = "local"` | 명시한 이름을 로컬 CA로 서명 |
| `site.tls = { cert = "chain.pem", key = "key.pem" }` | 설정 파일 기준 PEM 체인과 개인 키. 시작·재로드·인증서 교체 때 키 일치, 리프 유효 기간·용도와 DNS SAN, 체인 형식을 확인한다. 체인은 리프부터 중간 인증서 순으로 설치 |
| `site.tls = "off"` | HTTP 전용. 해당 이름에 TLS 라우팅을 허용하지 않음 |
| `server.acme.challenge` | 기본 `"http-01"`, 대안 `"tls-alpn-01"`. 한 번에 한 방식만 사용 |
| `server.acme.directory`, `server.acme.ca_cert` | 기본은 둘 다 생략. 격리 테스트에서만 `"https://127.0.0.1:14000/dir"` 형식의 주소와 Pebble API용 PEM 신뢰 루트를 함께 지정. 포트는 1–65535. 이때 `.test` 이름도 해당 로컬 CA에 주문 |

로컬·예약 이름은 `localhost`, `local`, `localdomain`, `test`, `internal`, `invalid`, `example`, `example.com`, `example.net`, `example.org`, `arpa`, `onion`과 각각의 하위 이름이다. 사설 DNS에서 다른 접미사를 사용한다면 `tls = "local"`을 지정한다. TLS는 SNI를 요구하므로 IP 주소만 지정한 사이트는 `tls = "off"`가 필요하다. 와일드카드는 한 레이블만 일치하며 공개 DNS 와일드카드는 수동 인증서를 사용한다. DNS-01은 지원하지 않는다.

이 표의 값은 재로드할 수 있다. 새 TLS 설정은 새 핸드셰이크부터, 라우팅은 기존 연결의 다음 요청부터 적용한다. 유효한 인증서가 없거나 SNI가 일치하지 않으면 핸드셰이크를 거절한다. SNI와 HTTP 호스트가 다르면 421을 반환한다. ALPN은 h2와 http/1.1을 지원한다. [TLS-ALPN-01](https://www.rfc-editor.org/rfc/rfc8737.html) 검증용 인증서는 전용 ALPN만 제안한 검증 연결에서만 사용하며 HTTP 요청을 받지 않는다.

## 발급과 갱신

공개 이름의 자동 HTTPS로 서버를 실행하면 [Let's Encrypt 약관](https://letsencrypt.org/repository/)에 동의하는 계정 등록 요청을 보낸다. 운영자는 실행 전에 약관과 도메인 관리 권한을 확인해야 한다. `check`에서는 네트워크 요청이나 키 생성을 하지 않는다. 외부 DNS A·AAAA가 이 서버를 가리키고 검증 방식에 맞춰 외부 TCP 80 또는 443이 리스너에 도달해야 한다. [Caddy 자동 HTTPS](https://caddyserver.com/docs/automatic-https)와 달리 보조 발급 기관이나 챌린지 자동 전환은 없다.

- 설정 디렉터리의 `.kubio/tls/` 아래에 0700 디렉터리와 0600 파일을 사용한다. 전용 계정으로 실행하고 상태 디렉터리를 웹 루트 밖의 영속 볼륨에 두며 암호화한 백업을 유지한다.
- 로컬 루트는 3,650일, 로컬 리프는 365일 유효하다. 루트 교체와 재등록은 운영자 책임이다. 수동 인증서는 운영자가 교체한 뒤 `kubio cert reload`로 적용한다.
- 자동 리프는 유효 기간의 마지막 1/3에 진입할 때 갱신한다. 갱신을 시작하는 시점은 만료 30일 전보다 빠르지 않다. 새 인증서의 이름·용도·유효 기간과 개인 키를 검사하며 공개 CA 발급 응답은 WebPKI 신뢰 루트로 체인도 검증한다. 원자적 파일 교체가 끝난 뒤 메모리의 인증서를 바꾼다. 실패하면 여전히 유효한 인증서를 유지한다.
- ACME 주문은 최대 4개 동시 실행, 한 번에 최대 120초다. 실패 후 5초부터 두 배씩 최대 3,600초까지 대기한다. 같은 설정을 재로드하면 진행 중인 주문과 대기를 공유한다. 호스트별 파일 잠금과 계정 쓰기 잠금을 사용한다. 여러 인스턴스의 저장소 공유는 지원하지 않는다.
- `kubio status`의 `certificate_expires_seconds`는 가장 이른 리프 만료 Unix 시각이다. TLS를 쓰지 않거나 발급 대기 중인 사이트가 있으면 0이다. 표준 오류의 `acme_error` 사건에는 호스트, 실패 단계와 재시도 대기 초를 기록한다. ACME 응답 원문과 키는 기록하지 않는다.

## 사이트별 인증서 상태

소유자 계정으로 실행한다. `status`와 `metrics`는 메모리의 상태를 읽는다. 조회를 반복해도 주문이나 디스크 검사를 시작하지 않는다.

```bash
kubio status -c site.toml
kubio metrics -c site.toml
```

`status`의 최상위 `generation`은 라우팅 설정 세대다. `certificates`는 TOML 순서의 배열이며 `site`는 0부터 시작한다. `host`는 설정 이름이다. 모든 시각은 UTC Unix 초이며 값이 없으면 `null`이다. 예를 들어 Linux에서 `date -u -d @1797407223`처럼 변환할 수 있다.

| 확인할 항목 | 해석 |
|---|---|
| `source`, `available` | `off`·`manual`·`local`·`acme`. 활성 리프가 있고 유효 시작 이상, 만료 미만이면 true. 실제 클라이언트가 체인을 신뢰하는지는 별도 확인한다. |
| `not_before`, `not_after`, `remaining_seconds` | 리프 유효 구간과 조회 시점의 잔여 초. 만료 뒤 잔여 0, 최초 대기 중에는 리프와 지문이 없다. |
| `fingerprint_sha256`, `version` | 공개 리프 DER의 SHA-256 소문자 64자리. 버전은 해당 관리 객체의 인증서 묶음 변경 번호다. 최초 0, 첫 활성 묶음 1. 같은 리프의 중간 인증서만 바뀌어도 증가할 수 있다. |
| `state` | `unmanaged`는 수동 또는 비활성, `pending`은 발급·갱신 차례 대기, `issuing`·`renewing`은 작업 중, `scheduled`는 다음 갱신 대기, `retry`는 실패 후 대기다. `available`과 따로 읽는다. |
| `renew_at`, `retry_at` | 예약된 다음 갱신 또는 재시도 예정 시각. 진행 중이거나 해당 일정이 없으면 비워 둔다. 실제 주문은 동시 상한과 스케줄링 때문에 늦어질 수 있다. |
| `last_success`, `last_failure` | 마지막 유효 묶음 로드 또는 성공한 작업과 마지막 실패 시각. 디스크 재사용도 로드 성공이다. |
| `failure_stage`, `failure_reason`, `consecutive_failures` | 마지막 실패 정보는 복구 후에도 남기고 연속 실패만 0으로 돌린다. `attempts`·`successes`·`failures`는 관리 객체의 작업 수다. |

자동 인증서 저장은 임시 파일 동기화 후 이름을 교체하기 직전과 메모리에 반영할 때 유효 기간을 다시 확인한다. 계정·호스트 파일 쓰기가 이미 시작됐다면 주문 취소 뒤에도 파일 잠금을 가진 작업이 끝날 수 있다. 설정 교체가 파일 쓰기를 되돌리지는 않는다.

같은 ACME 조건은 재로드해도 작업을 공유한다. 수동 인증서 전체 설정 교체와 프로세스 재시작은 새 관리 객체에서 시작할 수 있다. 버전만 비교하면 혼동할 수 있어 세대와 지문도 같이 확인한다. 재시작 전후의 실제 교체를 확인하려면 두 번 모두 새 전체 핸드셰이크로 측정한다.

## 경보 판정

`status.certificates[]`의 `observed_at`은 한 응답 전체에 공통인 UTC Unix 초다. `available`은 활성 리프의 `not_before ≤ observed_at < not_after`, `state`는 작업 상태, `risk`는 아래 조건 중 가장 높은 위험이다. `risk_reasons`에는 함께 해당하는 근거를, `action`에는 우선 확인할 조치를 담는다. 작업 중인 여러 사이트는 순서대로 읽으므로 응답이 모든 작업을 정지시키지는 않는다.

| 등급과 지표 값 | 조건 |
|---|---|
| `off`, 시계열 없음 | TLS 비활성. 관측 대상 수에서 제외한다. |
| `preparing` 4 | 첫 리프 대기 중이며 유예 시간 미만이고 실패가 없다. 준비는 별도 상태다. 숫자 크기로 등급을 정렬하지 않는다. |
| `unavailable` 3 | 만료 `expired`, 유효 시작 전 `not_yet_valid`, 첫 발급 유예 만료 `issuance_overdue` 또는 수동 리프 부재 `missing_leaf`. 최초 준비와 기존 서비스 중단은 원인으로 구분한다. |
| `critical` 2 | 제공 가능한 리프가 긴급 기한 안에 들거나, 실패한 작업의 재시도가 만료와 같거나 늦다. |
| `warning` 1 | 주의 기한 안, 해결되지 않은 발급·갱신·교체 실패, 재시도 시각 경과, 장시간 갱신 지연 중 하나에 해당한다. 유예 중 첫 발급 실패는 `available=false`인 주의다. |
| `normal` 0 | 유효한 리프에 현재 위험이 없다. 과거 실패 정보가 남아 있어도 정상일 수 있다. |

[설정](config.md#인증서-경보-설정)의 주의와 긴급 값을 각각 W와 C, `not_after − not_before`를 L초라고 한다. 수동은 W와 C를 그대로 쓴다. 로컬 CA와 ACME는 각각 `min(W, floor(L/6))`과 `min(C, floor(L/12))`를 쓴다. 잔여 초가 한계와 같아지는 순간부터 적용한다. 매우 짧은 리프에서는 두 경계가 겹치거나 0이 될 수 있다. 0에서는 만료가 우선한다. 예를 들어 L이 24초면 기본 정책의 경계는 4초와 2초다. 발급 직후의 실제 잔여 초와 유효 기간 전체 길이는 다를 수 있다.

`retry_margin_seconds = not_after − retry_at`이다. 둘 중 하나가 없으면 `null`이고 0과 음수도 그대로 보인다. 잔여 3초에 10초 뒤 재시도가 잡히면 여유는 −7초다. 대응할 수 있는 시간은 리프 만료까지이고, 실제 중단 길이는 별도 측정해야 한다. 양수도 완료 보장은 없다. `now > retry_at`이면 `retry_overdue`도 표시한다. 재시도를 시작해 예약 필드가 사라져도 해결되지 않은 실패와 이미 확인한 기한 초과 위험을 유지한다. 실패가 없는 자동 작업도 리프의 원래 갱신 예정 시각에서 120초 이상 지연되면 `renewal_delayed`를 표시한다. 이는 작업 중 `renew_at`이 비어 있어도 적용된다.

성공한 게시가 연속 실패를 지워도 리프 시간은 다시 판정한다. 같은 리프의 저장 문제만 해결됐다면 정상으로 돌아갈 수 있고, 만료 임박 또는 갱신 지연이면 위험이 남는다. 짧은 유효 리프를 올려 연결만 회복되는 경우도 있다. 체인 변경으로 증가한 `version`, 단순 `check` 성공, 이전 실패 기록만으로 경보를 해제하지 않는다.

## 사건과 관측 수명

프로세스당 한 작업이 관리 대상의 다음 시간 경계를 기다린다. 발급·실패·게시와 세대 변경 때 즉시 재평가한다. 유예·경과 시간은 단조 시계, 유효성과 예약은 UTC를 쓰고 늦어도 다음 30초 재검사 때 벽시계를 다시 읽는다. 정지·스케줄 지연 뒤에는 현재 상태를 계산하므로 정지 중 지나간 모든 중간 등급을 재구성할 수 없다. 사용자 요청이나 TLS 연결에는 경보 타이머가 없다.

- 표준 오류 JSON `certificate_risk`는 주의·긴급·불가에 진입하거나 그중 하나를 벗어나는 등급 변경을 한 번 기록한다. 동일 등급 안의 사유 변경은 조회에 반영한다. 자동 작업의 `certificate_job`은 시작·실패·게시를 각각 기록한다. 등급 전환과 따로 센다. `at_ms`는 서버 판정 시각이며 수집·전송 완료 시각은 아니다.
- `site`는 현재 순서다. `host`로 한 프로세스 안의 연속된 관측을 연결한다. 같은 이름은 재정렬과 정책 변경에도 직전 등급을 이어간다. 이름 제거·TLS 비활성은 이전 번호와 이전 세대를 담은 `certificate_unmonitored`다. 재추가·재시작은 새 관측이라 계속된 위험을 다시 기록할 수 있다. 구독이 끝난 세대의 갱신은 새 등급을 바꾸지 않는다.
- 처리 경로는 키가 없는 현재 상태와 제한된 전환 이력, 유한한 공용 로그 큐를 쓴다. 관측 중단을 복구로 세지 않는다. 등급이 위험에서 정상으로 바뀌면 정책 완화도 복구 누계에 포함된다. 준비로 바뀐 경우는 포함되지 않는다. 사건 누락과 서비스 복구를 판별하는 방법은 [운영 안내](operations.md#인증서-경보를-받았을-때)에 있다.

## 최근 전환 이력

[운영자 조회](operations.md#지나간-인증서-경보-확인)와 [실습](../examples/m34/README.md)에 명령과 결과 예가 있다. 실행 중인 한 프로세스의 모든 TLS 사이트가 **최근 256건**을 공유한다. 사건이 많은 다른 이름 때문에 한 사이트의 기록도 밀려날 수 있다. 디스크 기록은 없고 재시작 후 조회로 이전 실행을 복원할 수 없다.

- 기존 위험 전환을 확정하는 지점과 관측 종료 시점에서만 추가한다. 첫 정상, 재조회, 등급이 같은 재평가, 발급 시도 자체는 자리를 차지하지 않는다. 작업 시작이나 재시도 예약 해제 자체는 복구 근거가 아니다. 위험 이력은 표준 오류 큐에 넣기 전에 남는다.
- `run_id`는 32자리 소문자 16진수 실행 식별자, `seq`는 1부터 시작하는 전역 순번이다. 순번이 64비트 최댓값을 넘기 전 새 실행 구간을 연다. 시간 역행과 동일 밀리초를 허용한다. `at_ms`는 UTC Unix 밀리초, `elapsed_ms`는 이력 시작부터의 단조 경과다. `previous_duration_ms`는 같은 식별자의 직전 위험 진입과 종료가 모두 보관된 경우에만 계산한다. 발생 시각을 모르는 첫 관측, 관측 종료, 정상·준비 사이의 무경보 시간에는 길이를 추정하지 않는다.
- `host`·`identity`는 재정렬해도 이어진다. 재추가하면 새 식별자를 받는다. `generation`·`site`는 당시 설정 세대와 0부터 세는 번호다. 종료는 이전 번호와 함께 `ended_in_generation`에 제거된 세대를 남긴다. `source`·`version`은 이전과 같은 관리 객체 기준이다. 재로드 시 수동 묶음의 버전은 1부터 다시 시작할 수 있다.
- `previous`와 `risk`는 직전과 새 등급이다. `previous_reasons`는 직전 평가, `risk_reasons`는 이번 평가의 사유다. `failure_stage`는 미해결 작업 실패의 단계다. `available`·`not_after`·`remaining_seconds`·`retry_margin_seconds`는 당시 서버 판정과 초 단위 사실이다. 값이 없으면 `null`이다.
- `trigger`는 시간 재평가 `clock`, 수동 교체 시도 `manual_reload`, 자동 게시 `automatic_publish`, 자동 작업 `job`, 최초 관측 `install`, 정책 변경 `policy_change`, 그 밖의 설정 적용 `reload`, 제거 `removed`, TLS 해제 `tls_off`, 미확정 `unknown`을 구분한다. 변경 후 사실을 직전 정책으로 평가했을 때 기존 등급이 유지돼야 정책 변경으로 분류한다. 계기는 외부 장애의 근본 원인을 확정하지 않는다.
- 소유자 소켓에 `cert events` 한 줄만 전달한다. 같은 잠금에서 확정한 불변 사건 참조를 복사한 뒤 잠금을 풀고 직렬화한다. 일반 관리 응답 1 MiB, 읽기 2초·쓰기 1초·클라이언트 30초, 동시 관리 작업 16개의 기존 한도를 쓴다. 일반 `status`와 `metrics`에는 사건 목록을 넣지 않는다. 새 요청·핸드셰이크·발급 경로에 조회 작업을 붙이지 않는다.

## 수동 파일 교체

```bash
kubio check -c site.toml
kubio cert reload -c site.toml
kubio status -c site.toml
```

1. 현재 설정에 승인된 경로의 체인과 키를 안전한 위치에 임시 보관한다. 원래의 소유자와 접근 권한을 유지한다. 새 파일은 같은 파일 시스템에 준비한 뒤 경로별로 교체한다. 두 경로의 교체가 끝나기 전에는 명령을 실행하지 않는다.
2. `check`는 디스크 TOML 전체를 검사한다. `cert reload`는 그 파일명으로 관리 소켓을 찾고 **현재 실행 중인 설정의 수동 경로**만 읽는다. TOML에서만 고친 리스너·원점·인증 정책·파일 경로는 적용되지 않는다. 각 PEM은 일반 파일이고 4MiB 이하여야 한다. 정적 파일 사이트가 있으면 Linux의 `/proc/self/fd`로 연 키 파일의 실제 경로를 검사한다. 정적 루트로 바뀐 링크는 `key_in_static_root`로 거절한다. 운영자가 디렉터리와 링크를 관리해야 한다. 하드 링크나 별도 마운트로 같은 키를 웹 루트에 노출하지 않는다.
3. 모든 수동 후보를 준비한 뒤 세대와 유효 기간을 확인하고 한 번에 게시한다. 실패하면 `site[번호].tls`와 사유 코드가 나온다. 실패한 사이트의 진단만 갱신하고 모든 활성 키를 유지한다. 정상 응답 `{"generation":1,"changed":2}`의 `changed`는 바뀐 묶음 수다. 같은 파일을 다시 읽으면 0이다.
4. 새 TCP와 QUIC 전체 핸드셰이크에서 리프 지문과 발급 체인, 실제 호스트 이름을 확인한다. 기존 연결의 WebSocket·SSE·진행 요청은 계속된다. [TLS 세션 재개](https://www.rfc-editor.org/rfc/rfc8446.html#section-2.2)는 새 인증서를 보내지 않을 수 있다. 키 유출 시 기존 세션을 즉시 철회하는 기능은 제공하지 않는다.
5. 검증이 끝나면 임시 키 사본을 보안 정책에 따라 정리한다. [실패·재시작 복구 절차](operations.md#인증서-장애-대응)를 따른다.

리프부터 중간 인증서 순서로 보내며 서버는 DER 파싱, 연결된 발급자 이름과 CA 여부, 리프 이름·기간·용도·키 일치를 확인한다. 수동 PEM만으로 공개 신뢰를 보증하지 않는다. 신뢰할 루트가 있는 클라이언트에서 별도 검증한다.

## 자동 HTTPS의 신뢰 경계

- 로컬 CA는 `root.pem`과 비공개 `root-key.pem`을 사용한다. 리프는 해당 루트로 체인을 확인한다. 개발용 클라이언트에만 공개 루트를 지정한다. 루트 만료 전에 별도 교체·신뢰 배포가 필요하다.
- ACME 계정은 주문 권한을 위한 자료다. `ca_cert`는 루프백 Pebble **API**의 HTTPS 연결을 검증한다. 발급 리프를 신뢰할 루트는 따로 가져와 검증한다. 공개 ACME 응답은 서버도 WebPKI 루트로 검사한다. 시험용 Pebble에서는 발급 체인의 최종 신뢰를 별도 로컬 클라이언트가 확인한다.
- `.kubio/tls/pebble-포트`에 승인된 API 루트의 공개 PEM을 고정한다. 루트가 바뀌거나 M31까지의 디렉터리에서 원래 루트를 확인할 수 없으면 별도 지문 경로를 사용한다. 이전 계정과 파일을 지우지 않는다. 같은 API 루트를 사용하면서 발급 기관 자체를 재생성한 시험은 새 상태 디렉터리에서 시작한다.
- [HTTP-01](https://www.rfc-editor.org/rfc/rfc8555.html#section-8.3)은 일치하는 챌린지 경로를 업무 처리 전에 응답한다. [TLS-ALPN-01](https://www.rfc-editor.org/rfc/rfc8737.html)은 전용 프로토콜만 제시한 경우에 사용한다. 파일 쓰기 실패나 만료 시 다른 호스트의 인증서로 대체하지 않는다.
- [실습](../examples/m32/README.md)과 [M32 기록](../bench/M32.md)은 로컬 전용이다. `.test`는 명시적인 시험 디렉터리와 API 루트를 지정했을 때만 Pebble에 주문한다. 운영 도메인으로 예제를 실행하지 않는다.

## 자동 검증

Python 3과 OpenSSL CLI로 `KUBIO=/path/to/kubio python3 tests/tls.py`를 실행한다. `--h2`는 Python `h2` 패키지로 동일한 TCP 연결에서 재로드 전후 HTTP/2 스트림 응답을 확인한다.

`--pebble`은 [Pebble v2.10.3](https://github.com/letsencrypt/pebble/releases/tag/v2.10.3)과 `pebble-challtestsrv`를 요구한다. 아래는 Linux x86_64용 도구를 준비하고 전체 검증을 실행하는 예다. 첫 다운로드와 빌드에는 외부 네트워크가 필요하다. 테스트는 루프백에서만 자체 DNS와 HTTPS CA를 띄운다.

```bash
set -eu
work=$(mktemp -d "${TMPDIR:?}/kubio-tls.XXXXXXXX")
export CARGO_TARGET_DIR="$work/target"
cargo build --locked
export KUBIO="$CARGO_TARGET_DIR/debug/kubio"
uv venv "$work/venv"
uv pip install --python "$work/venv/bin/python" h2
(
  cd "$work"
  for tool in pebble pebble-challtestsrv; do
    file="$tool-linux-amd64.tar.gz"
    curl -fLsS -O "https://github.com/letsencrypt/pebble/releases/download/v2.10.3/$file"
  done
  sha256sum -c <<'HASHES'
7e33cf3e426b67e9e647c44e8cc91683caa8ab331f7a99e5e27fcee291c4c7e2  pebble-linux-amd64.tar.gz
00b2c5ef525cd8ad56cda898a7cac6169a10b0fd3f2a7456fe0cec92e7b36cb6  pebble-challtestsrv-linux-amd64.tar.gz
HASHES
  for tool in pebble pebble-challtestsrv; do
    tar -xzf "$tool-linux-amd64.tar.gz"
    chmod u+x "$tool-linux-amd64/linux/amd64/$tool"
  done
)
export PEBBLE="$work/pebble-linux-amd64/linux/amd64/pebble"
export CHALLTESTSRV="$work/pebble-challtestsrv-linux-amd64/linux/amd64/pebble-challtestsrv"
"$work/venv/bin/python" tests/tls.py --h2 --pebble
```

각 챌린지를 별도로 실행한다. 실제 검증 요청과 22초 수명 설정으로 발급, 재시작 시 동일 일련번호, 반복 재로드 후 단일 갱신, CA 중단 시 기존 인증서 보존과 지수 백오프를 검사한다. Pebble의 인증 생략 모드와 재사용을 끄며 클라이언트는 모든 서버의 인증서를 검증한다. 공인 CA 발급과 실제 운영 도메인 전환은 시험하지 않는다.
