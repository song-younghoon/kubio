# 설정 참조

[M35 주문 서비스 설정 틀](../examples/m35/orders.toml.in)은 SPA와 공개 응답, 외부 인증, 업무 장애 제외, 두 번째 HTTPS 이름을 함께 쓴다. [실습](../examples/m35/README.md)이 임시 주소와 일회용 인증서를 채운다.

기존 TOML 형식을 그대로 사용한다. [Caddyfile 이식 도구](migrate-cli.md)는 입력 디렉터리 기준의 파일 참조를 절대 경로로 변환한다. 자동 변환은 이 문서의 일부 설정에 한정된다.

`kubio check -c <파일>`은 TOML을 읽고 내부 라우트와 풀을 구성한다. 정적 루트, 수동 인증서, 키와 CA 파일의 로컬 읽기 검증을 포함한다. 리스너, 관리 소켓, 상태 파일, 외부 DNS 조회, 상태 점검 요청이나 ACME 주문을 만들지 않는다. 상대 경로의 기준은 설정 파일이 있는 디렉터리다. 알 수 없는 키나 잘못된 조합은 오류다. TOML 오류는 파일과 줄·열을 표시하고 의미 검증은 해당 표 또는 설정 항목의 시작을 가리킨다. 실패 시 종료 코드는 0이 아니다.

[M18](../bench/M18.md)은 설정 키와 기본값을 변경하지 않았다. `requests`, `max_in_flight`, `max_queue`와 `max_idle`은 계속 독립된 한도다. 스트리밍과 업그레이드는 전송이 끝날 때까지 원점 허가를 보유한다.

[M16](../bench/M16.md)에서도 기존 TOML과 기본값을 유지한다. 재작성 경로와 접두사 제거에 필요한 정보는 설정을 읽을 때 준비한다. Host, 요청 조건, 인증과 원점 건강 상태는 요청마다 확인한다. 추가 설정이나 변환은 필요 없다.

## 서버와 제한

| 위치 | 기본값 | 허용 범위와 단위 | 재로드 |
|---|---|---|---|
| `server.http_listen` | `0.0.0.0:80` | IP와 1~65535 포트. IPv6는 대괄호 사용 | 가능 |
| `server.https_listen` | `0.0.0.0:443` | 같은 형식. TLS 사이트가 있을 때만 TCP 바인딩 | 가능 |
| `server.http3` | false | true면 같은 HTTPS 주소의 UDP 사용. 기본 빌드와 TLS 사이트 필요 | 가능 |
| `server.access_log` | false | true면 요청 ID 응답 헤더와 JSON 접근 로그 | 가능 |
| `server.acme` | 공개 이름에 HTTP-01 | [인증서 정책](tls.md) 참조 | 가능 |

수신 TLS와 QUIC은 클라이언트가 지원할 때 X25519MLKEM768을 협상할 수 있다. 기존 P-384, X25519, P-256도 계속 지원한다. 키 교환 정책은 빌드에 포함되며 별도 TOML 키가 없다. [설계 근거](design.md#5-m7-수신-tls-키-교환)를 참조한다.

아래 키는 모두 `[server.limits]`에 적는 정수다. 프로세스 전체와 이미 맺은 연결의 한도를 일관되게 유지하기 위해 변경 시 재시작한다. 다른 설정은 별도 설명이 없으면 재로드할 수 있다.

| 키 | 기본값 | 유효 범위 | 의미 |
|---|---:|---:|---|
| `connections` | 2048 | 1~1000000 | TCP와 QUIC 연결 합계. WebSocket 포함. 초과 시 새 연결 거절 |
| `requests` | 2048 | 1~1000000 | 응답 본문까지 진행 중인 HTTP 요청. 추가 대기 없이 503 |
| `streams` | 100 | 1~4096 | HTTP/2·3 연결당 동시 스트림 |
| `header_bytes` | 32768 | 8192~1048576 | HTTP/1 읽기 버퍼와 헤더, HTTP/2 헤더 목록, HTTP/3 필드 섹션의 바이트 상한 |
| `body_bytes` | 268435456 | 1~1099511627776 | 수신 요청 본문 바이트 상한. 선언 길이 초과 시 413. 길이 미상은 읽는 동안 제한 |
| `header_timeout_s` | 10 | 1~86400 | TLS 협상, HTTP/1 헤더와 QUIC 요청 헤더, HTTP/2 ping 응답 대기 초 |
| `body_idle_s` | 60 | 1~86400 | 본문 프레임 대기, 소켓 쓰기, QUIC 유휴 제한 및 HTTP/2 ping 간격 초 |
| `grace_s` | 30 | 1~86400 | 재로드 전 요청·터널 또는 프로세스 종료 시 유예 초 |
| `log_buffer` | 1024 | 1~65536 | 비동기 로그 대기 건수. 초과분은 버리고 계수 |

알려진 길이가 없는 요청은 백엔드에 일부 바이트가 전달된 후 상한을 만날 수 있다. 이미 응답이 시작됐으면 연결 또는 스트림을 끝낸다. 응답 데이터는 전체 크기를 메모리에 모으지 않는다. HTTP/2의 부분 헤더 수신과 흐름 제어로 중단된 스트림에는 별도 절대 시한이 없다. 하위 라이브러리와 소켓의 제한도 적용된다. 운영 시 FD 한도에 관리·업스트림 연결과 열린 파일을 포함한다.

## 인증서 경보 설정

아래 로컬 예제의 `[server.certificate_alerts]`는 모든 사이트에 적용되는 기본값을 보여 준다. 생략한 항목에는 같은 기본값이 적용된다. 단위는 정수 초다.

```toml
[server]
http_listen = "127.0.0.1:8080"
https_listen = "127.0.0.1:8443"

[server.certificate_alerts]
warning_seconds = 1209600
critical_seconds = 259200
initial_grace_seconds = 120

[[site]]
host = "localhost"
[[site.route]]
respond = { status = 200, body = "ok" }
```

- `1 ≤ critical_seconds < warning_seconds ≤ 31536000`. 수동 인증서는 만료 14일 전부터 주의, 3일 전부터 긴급이다. 자동 인증서에는 짧은 수명을 고려한 [유효 기간 상한](tls.md#경보-판정)이 있다.
- `1 ≤ initial_grace_seconds ≤ 86400`. 리프가 없는 관리 객체의 첫 발급 유예 시간이다. 최초 발급 실패는 유예 중에도 즉시 표시한다. 기존 리프의 만료를 유예하지 않는다.
- `check`와 `reload`에서 범위·타입·알 수 없는 키를 검사한다. 잘못된 교체는 기존 세대를 유지한다. 정책 변경은 `reload` 성공 직후 재평가한다. 같은 자동 관리 객체를 재사용하면 최초 대기 시간도 이어진다. `cert reload`는 이 표를 적용하지 않는다. 경보 설정은 발급·갱신 일정과 무관하다.

## 사이트

**전단 주소 정책** · 현행 K에는 `site.client_ip`, `site.rate_limit`, `route.allow_cidrs`, `route.deny_cidrs`, `route.rate_limit`이 없다. [M37 후보 전용 설정](m37-client.md)은 [기본 경로 지연 판정](../bench/M37.md)으로 보류했다. 운영 설정에 이 키를 넣거나 자동 이식 결과에 임의로 추가하지 않는다.

`[[site]]`를 한 개 이상 적는다. 각 사이트에는 `host`가 필요하다. DNS 이름은 ASCII로 적고 국제화 이름은 A-label로 바꾼다. 대소문자와 마지막 점은 무시한다. 포트는 포함하지 않는다. 정확한 이름이 우선하고 `*.example.com`은 한 레이블에만 일치한다. 중복 이름은 거절한다. 미등록 이름은 404, 유효하지 않은 호스트는 400, TLS의 SNI와 다른 등록 호스트는 421이다.

| 키 | 기본값 | 의미 |
|---|---|---|
| `tls` | `"auto"` | `"off"`, `"local"`, `"auto"` 또는 PEM `{ cert = "...", key = "..." }`. [상세](tls.md) |
| `http_exceptions` | 빈 배열 | TLS 사이트에서 HTTP로도 허용할 정확한 원래 경로 목록. 쿼리 제외 |
| `proxy` | 없음 | HTTP(S) 또는 명시적 h2c 원점. 무조건 일치하는 경로 하나로 변환. route와 함께 사용 금지 |
| `compress` | false | true면 조건에 따라 zstd와 gzip 협상 |
| `errors` | 빈 표 | 400~599의 세 자리 상태 코드를 문자열 본문으로 교체. 예를 들어 `errors = { 404 = "missing" }` |
| `route` | 없음 | proxy를 생략했다면 한 개 이상 필요 |

## 경로와 처리 순서

`[[site.route]]`를 위에서 아래로 평가한다. 모든 조건이 맞는 첫 경로를 선택하고 재매칭하지 않는다. 조건 없는 경로는 마지막에만 둘 수 있다. 매칭에 실패하면 404다. 경로는 슬래시로 시작하며 쿼리와 프래그먼트를 포함하지 않는다. 모호한 점 경로나 인코딩한 구분자는 거부한다.

| 키 | 생략 시 동작 | 의미 |
|---|---|---|
| `path`, `path_prefix` | 경로 제한 없음 | 둘 중 하나. 디코딩된 정확한 경로 또는 세그먼트 경계 접두사. `/api`는 `/apix`에 불일치 |
| `descendants_only` | false | `path_prefix`가 루트 이외의 경로일 때만 true 허용. `/api/`와 `/api/v1`을 포함하고 `/api`는 제외 |
| `path_ascii_case_insensitive` | false | `path` 또는 `path_prefix`의 ASCII 대소문자 구분만 해제. 디코딩 후 판단하고 접미사의 원래 바이트와 파일명은 유지 |
| `method` | 모든 메서드 | HTTP 메서드 토큰 하나, 대소문자 구별. CONNECT 미지원 |
| `headers`, `query` | 제한 없음 | 문자열 표. 각 키에 대해 값 하나 이상이 정확히 일치. 쿼리는 form URL 방식으로 디코딩 |
| `basic_auth` | 인증 없음 | 기존 단일 Argon2id 또는 [고정 계정 목록](#basic-인증과-사용자-식별). 올바른 자격만 승인하고 원점 요청에서 Authorization 제거 |
| `forward_auth` | 인증 없음 | 기존 문자열 URL 또는 [외부 인증 표](#외부-인증과-요청별-신원). GET 위임, 2xx 승인. Basic과 함께 사용 금지 |
| `strict_query` | false | true면 `query` 조건이 필요하다. 원시 쿼리에 이스케이프하지 않은 세미콜론이나 잘못된 % 인코딩이 하나라도 있으면 해당 조건은 불일치한다. 다른 경로가 선택될 수 있으므로 기본 분기의 보호 정책을 확인한다. |
| `rewrite_before_auth` | false | true면 표 형식 `forward_auth`와 `rewrite` 또는 유효한 `strip_prefix`가 필요하다. URI만 먼저 바꾼다. |
| `rewrite` | 원래 경로 | 고정 절대 경로로 교체하고 원래 쿼리 유지 |
| `rewrite_query` | 기존 쿼리 유지 | `rewrite`와 `proxy` 또는 `upstream`이 필요. `"v=2&k=%2B"`로 전체 교체, `""`로 삭제. 앞의 물음표, 공백, 제어문자, 역슬래시, #, 잘못된 % 인코딩, 비ASCII 원문 불가 |
| `redirect_status` | 308 | `redirect`가 있을 때 301·302·303·307·308 중 하나 |
| `preserve_query` | false | 기존 쿼리를 `redirect` 위치 뒤에 그대로 붙임. 쿼리·프래그먼트가 이미 있는 목적지는 거절. 민감한 쿼리를 다른 호스트로 전달하지 않도록 주의 |
| `preserve_host` | false | 평문 HTTP/1.1 원점만 있는 프록시에서 검증한 수신 Host와 포트를 전달. TLS·h2c·혼합 풀에서는 거절. 연결 주소와 신뢰 정책은 그대로 |
| `append_response_headers` | 빈 표 | `{ Set-Cookie = ["a=1", "b=2"] }`처럼 기존 값 뒤에 독립 필드로 추가. Set-Cookie와 Link 각각 단일행 문자열 1~32개, 이름 중복·교체·삭제 충돌 거절 |
| `errors` | 빈 표 | `files` 처리에서 발생한 오류의 본문만 교체. 사이트와 같은 400~599 키. 사이트 오류 페이지보다 우선하며 프록시 404와 파일 처리 전 인증 거절에는 적용하지 않음 |
| `files.canonical_uris` | false | 직접 찾은 파일·디렉터리 인덱스의 끝 슬래시를 308로 정리. `strip_prefix` 또는 `rewrite`와 함께 켤 수 없음 |
| `strip_prefix` | false | true면 매칭한 접두사 제거. path_prefix 필수. rewrite와 함께 사용 금지 |
| `request_headers`, `response_headers` | 변경 없음 | 헤더 이름과 새 문자열 값의 표 |
| `remove_request_headers`, `remove_response_headers` | 제거 없음 | 제거할 헤더 이름 배열. 같은 이름의 교체·제거 동시 지정 금지 |

인증 후 요청 헤더와 경로를 변경하고 최종 처리를 수행한다. 전송 방식, 메시지 경계, Host, Alt-Svc를 헤더 편집으로 바꿀 수 없다. 프록시 주소 관련 헤더는 실제 연결 정보로 재구성한다. 아래 동작 중 한 개만 지정한다.

| 최종 동작 | 값 |
|---|---|
| `respond` | `{ status = 200, body = "ok" }`. status는 200~599, body 기본값은 빈 문자열. 204·205·304는 본문 금지 |
| `redirect` | 기본 308로 이동할 절대 경로나 HTTP(S) URL |
| `proxy` | 원점 한 개. 대상 경로는 rewrite로 변경 |
| `upstream` | [이름 있는 풀](proxy.md)의 이름 |
| `files` | [정적 루트·인덱스·대체 경로](files.md) |

M22에서 추가한 선택지는 모두 재로드 가능하다. 유효한 이전 TOML의 우선순위와 기본값은 같다. 새 키를 읽을 수 없는 구버전으로 복원할 때는 설정 파일도 함께 되돌린다. [파일과 API](../examples/m22/sites/kubio.toml.in)와 [인증 스트리밍](../examples/m22/streams/kubio.toml.in) 예제의 자리표시는 시험기가 실제 포트로 교체한다.

## 인증과 URI 변경

요청을 받을 때 원래 경로·메서드·헤더·쿼리로 첫 일치 라우트 하나를 선택한다. URI를 바꿔도 다시 선택하지 않는다. 정확 경로 `/api`는 `/api/`와 다르다. `path_prefix = "/api"`에 `descendants_only = true`를 함께 쓰면 `/api/`와 하위 경로만 선택한다. [실행 예제](../examples/m29/README.md)는 원래 경로를 확인한 뒤 아래처럼 전달한다. 다음은 해당 라우트만 발췌한 예다.

```text
[[site.route]]
path = "/api/orders"
path_ascii_case_insensitive = true
proxy = "http://127.0.0.1:9101"
preserve_host = true
rewrite = "/internal/orders"
forward_auth = { url = "http://127.0.0.1:9191/verify", strip_credentials = true }
```

| 설정 | `POST /api/orders?view=full`의 검증 GET | X-Forwarded-Uri | 승인 후 POST |
|---|---|---|---|
| 기본 순서 | `/verify?view=full` | `/api/orders?view=full` | `/internal/orders?view=full` |
| `rewrite_before_auth = true`와 `rewrite_query = "view=compact"` | `/verify?view=compact` | `/internal/orders?view=compact` | `/internal/orders?view=compact` |

쿼리 설정을 생략하면 키의 반복·순서·빈 값과 원래 인코딩이 유지된다. `rewrite_query = ""`는 쿼리 전체를 없앤다. 접두사를 제거할 때는 매칭한 세그먼트 수만큼 원본 바이트를 건너뛴다. 빈 나머지는 `/`다. 고정 재작성과 접두사 제거를 동시에 지정할 수 없다. 신원 필터는 사이트 전체에 적용한다. 자격 제거와 요청 헤더 편집은 승인 후에만 한다. 인증 거절과 장애는 그대로 해당 라우트에서 끝나며 변환 결과가 URI 길이 한계를 초과하면 414로 끝난다.

두 옵션은 재로드로 변경할 수 있다. 이전 요청은 시작할 때 선택한 정책으로 마친다. **인증 서버가 어떤 경로를 허용하는지 확인한 뒤 순서를 정한다.** 공개 예외는 명시한 정확 경로로 한정하고 마지막 분기에는 필요에 따라 고정 404를 둔다. [운영 점검](operations.md#인증-경로-교체와-롤백)을 따른다.

## 외부 인증과 요청별 신원

`forward_auth`는 한 라우트에서 `basic_auth`와 함께 쓸 수 없다. 두 형식 모두 원래 요청의 본문을 읽기 전에 인증 서버로 별도 GET을 보낸다. 인증 결과는 저장하지 않는다.

- **기존 문자열** `forward_auth = "http://127.0.0.1:9191/verify"`는 인증 대상의 Host와 설정한 URL을 쓴다. 원래 URI는 `X-Forwarded-Uri`로 전한다. 승인 시 신원을 복사하지 않고 별도 편집이 없으면 자격도 원점으로 간다.
- **표 형식**은 TLS 사이트에서 `http_exceptions` 없이, 업무용 프록시 경로에 지정한다. 변환 순서는 [인증과 URI 변경](#인증과-uri-변경)을 따른다. 아래는 수동 인증서를 준비한 사이트에 넣는 예다. 전체 파일은 [로컬 예제](migrate-cli.md#외부-인증-이식)로 생성한다.

```text
[[site.route]]
proxy = "http://127.0.0.1:9101"
preserve_host = true

[site.route.forward_auth]
url = "http://127.0.0.1:9191/verify"
strip_credentials = true
copy_headers = { Remote-User = "X-Authenticated-User", Remote-Groups = "X-Authenticated-Groups" }
timeout_ms = 5000
max_in_flight = 128
```

| 표 항목 | 의미와 범위 |
|---|---|
| `url` | 필수. 고정 HTTP(S) 주소와 검증 경로. 자격·쿼리·프래그먼트·동적 식 금지. 평문은 신뢰할 수 있는 루프백에서만 사용 권장. HTTPS는 인증서 검증을 유지한다. |
| `strip_credentials` | 필수, `true`만 허용. 승인 후 업무 요청의 Authorization과 Cookie를 모두 제거한다. 이 자격을 정적 편집으로 다시 넣을 수 없다. |
| `copy_headers` | 생략 시 복사하지 않는다. 사용자 한 필드와 선택적 그룹 한 필드를 `원본 = "목적지"`로 지정한다. 이름 유지도 같은 방법을 쓴다. 사용자끼리 `Remote-User` 또는 `X-Authenticated-User`, 그룹끼리 `Remote-Groups` 또는 `X-Authenticated-Groups`를 쓴다. |
| `timeout_ms` | 기본 5,000 ms, 1~60,000. 풀 진입·연결·최종 헤더·인증 응답 본문까지 한 번의 시한이다. 연결에는 별도로 3초 제한이 먼저 적용될 수 있다. 일반 업로드·헤더·본문 시한과 독립이다. |
| `max_in_flight` | 기본 128, 1~128. 라우트와 세대별 인증 풀의 동시 요청 상한이다. 큐와 재시도는 없다. 업무 원점 허가는 승인 후 얻는다. |

검증 GET에는 원래 사이트 Host와 인증 시점의 쿼리를 사용한다. 원래 메서드·인증 시점의 경로와 쿼리·호스트·스킴·연결 IP는 `X-Forwarded-Method`, `X-Forwarded-Uri`, `X-Forwarded-Host`, `X-Forwarded-Proto`, `X-Forwarded-For`에 넣는다. 입력 자격은 Authorization과 Cookie만 복사한다. 추가 헤더나 클라이언트의 전달 주소를 인증 정책에서 요구하면 이 구성을 적용하지 않는다. Authorization 중복 또는 Connection으로 자격 필드를 지목한 요청은 400으로 거절한다.

유효한 **2xx 자체가 승인 조건**이다. 사용자나 그룹이 없거나 비어 있으면 해당 필드를 빼고 전달한다. 사용자가 반드시 필요한 서비스는 인증 서버에서 누락 시 401 또는 403을 반환해야 한다. 한 역할에 값 하나만 허용한다. 앞뒤 공백 없는 출력 가능 ASCII로 사용자 256바이트, 그룹 1,024바이트, 합계 1,152바이트까지다. 사용자는 쉼표를 금지한다. 그룹은 한 줄 그대로 전달하며 목록으로 재해석하지 않는다. 같은 이름의 여러 행, 잘못된 값이나 크기 초과는 502로 거절하고 일부만 복사하지 않는다. Connection이 지목한 필드는 복사 대상에서 제외한다.

표 형식이 있는 사이트의 **모든 분기**에서 네 신원 필드와 하이픈을 밑줄로 바꾼 별칭을 클라이언트 요청, 응답, 양방향 트레일러에서 제거한다. 매처·정적 헤더 편집과의 충돌은 시작 전에 거절한다. 여러 경로가 있는 경우 디코딩 후 비ASCII 경로는 404다. 공개 분기가 자격을 받으면 안 되는 경우 별도로 `remove_request_headers = ["Authorization", "Cookie"]`를 둔다. 다른 사이트의 같은 업무 원점 접근도 따로 통제해야 한다.

인증 응답은 최대 65,536바이트다. 2xx 본문은 읽으면서 버리고, 거절 본문만 한도 안에서 모은다. 인증이 완료되기 전에는 업무 원점을 호출하지 않는다. 일반 거절의 상태·챌린지·Location·복수 Set-Cookie와 본문을 전달하고 리다이렉트를 따라가지 않는다. 기존 `site.errors`로 오류 본문을 교체하면 WWW-Authenticate 등 기존 보존 목록만 남고 쿠키 등 다른 필드는 사라질 수 있다. [장애 대응과 세션 철회](operations.md#외부-인증-장애와-복구)를 참고한다.

## Basic 인증과 사용자 식별

기존 `basic_auth = { user = "...", hash = "..." }`는 단일 Argon2id와 realm `kubio`를 유지한다. 대소문자와 UTF-8 바이트를 구별하고 빈 이름, 콜론과 제어 문자를 거절한다. 새 옵션을 쓰려면 아래와 같이 목록 형태로 교체한다. 아래는 설명용이며 실제 해시가 들어간 설정은 [합성 예제](migrate-cli.md#두-계정으로-변환과-차단-확인하기)에서 만들 수 있다.

```text
[[site.route]]
path_prefix = "/private"
proxy = "http://127.0.0.1:9101"

[site.route.basic_auth]
algorithm = "bcrypt"
realm = "team"
user_header = "X-Authenticated-User"
users = [
  { user = "<첫 사용자명>", hash = "<첫 해시>" },
  { user = "<두 번째 사용자명>", hash = "<두 번째 해시>" },
]
```

- 목록은 TLS 사이트에서만 허용한다. 같은 사이트에 `http_exceptions`를 함께 지정할 수 없다. 네이티브 설정에서 파일과 고정 응답도 보호할 수 있다. `user_header`는 프록시 전용이다. `forward_auth`와 `basic_auth`는 한 경로에 하나만 둔다.
- `algorithm`은 한 목록에 `bcrypt` 또는 `argon2id` 하나를 명시한다. 기존 단일 키와 목록 혼용, 빈 목록, 중복·불완전한 계정, 형식·비용 오류는 전체 설정을 거절한다. 해시의 형식 검사는 실제 비밀번호 확인을 대신할 수 없다.
- 새 사용자명은 ASCII 영숫자와 `_.@+-`로 구성한 1~128바이트다. 앞뒤 공백과 대소문자를 정규화하지 않는다. `realm`은 같은 문자와 내부 공백으로 구성한 1~128바이트이며 기본값은 `kubio`다. 이식 도구는 Caddy에서 생략한 realm을 `restricted`로 명시한다.
- 계정은 정책 하나에 1~256개, 경로별 복제를 포함하여 설정 전체에 목록 항목 4,096개까지다. 시작·재로드 시 각 경로에 조회 테이블을 만들어 입력 확장과 상주 메모리를 제한한다. 최대 크기의 목록 하나는 16개 경로까지 반복 가능하다. [경계 검사](../tests/test_migrate_auth.py)에서 17번째는 차단한다. 일반 요청에서는 목록을 순회하지 않는다.
- bcrypt는 60자 해시, 2a·2b·2y, 비용 04~14를 받는다. 비용이 1 증가하면 연산량이 약 두 배가 되므로 변환만으로 비용 허용 여부를 판단하지 않는다. 비밀번호는 제어 문자가 없는 72바이트 이하만 검증한다. 초과 입력의 앞부분만으로 인증하지 않는다. Argon2id는 목록에서 PHC v19, 메모리 8,192~65,536 KiB, 반복 1~10, 병렬도 1~8을 쓴다. Authorization에서 인코딩된 부분은 4,096바이트가 상한이다.
- 사용자 ID는 기본적으로 전달하지 않는다. 켜면 인증 성공 요청의 사용자명 하나만 `X-Authenticated-User`에 쓴다. 클라이언트가 보낸 동명 필드·밑줄 별칭을 공개 경로에서도 제거한다. 원점 응답과 트레일러도 해당 이름을 제거한다. 이 이름은 라우트의 정적 편집과 매처에 예약된다. 보호된 요청에서 자격을 다시 설정할 수 없다.
- 경로가 여러 개인 사이트에 새 계정 목록을 사용하면 디코딩한 비ASCII 경로는 404로 거절한다. Caddy의 대소문자 처리와 달라 보호 경로가 공개 기본 경로로 빠질 수 있는 모호성을 피한다. [경로 경계와 제한](migrate-cli.md#공개-분기와-보호-분기가-같은-원점으로-갈-때)을 확인한다.

프로세스 전체에서 두 개의 검증 작업만 허용한다. 인증 실패는 401과 `WWW-Authenticate`, 허가 부족은 503이다. 동시 작업 수와 기존 스트림 처리는 [운영 절차](operations.md#basic-계정-교체와-복구)를 따른다.

## 승인 뒤 업무 원점 선택

표 형태의 `forward_auth`와 `upstream`을 같은 경로에서 쓸 수 있다. 인증 GET은 URL에 지정한 한 곳으로 보낸다. 승인된 요청은 그 시점의 사용자·그룹과 원래 본문을 보존하고 `upstream`이 가리키는 **같은 설정 세대의 업무 풀**에서 목적지를 선택한다. 거절은 업무 허가나 커서를 쓰지 않는다. 다른 분기와 대상 주소가 같아도 풀 이름이 다르면 상태와 한도가 독립적이다.

- `[upstream.<이름>]`의 `balance`는 `round_robin`(기본), `random`, `first`, `least_conn` 중 하나다. `random_ties`는 기본 false이며 true를 쓰려면 `least_conn`이 필요하다. `passive_health`는 기본 true다. 두 항목 모두 부울이며 재로드할 수 있다. [선택과 장애 처리](proxy.md#부하-분산과-수동-제외)
- `preserve_host=true`는 인증된 업무 요청에서 수신 Host를 보존한다. 점검은 접속 원점의 Host와 점검 전용 필드를 사용한다. 이식 도구가 생성한 [예제](../examples/m30/README.md)에서 승인 후 URI, 설정 이름과 수신표를 대조한다. 직접 쓴 TOML에서도 인증 주소와 업무 원점, 신원 신뢰 범위가 다른 원점은 분리한다.

## 업무 응답을 이용한 제외

기존 설정은 그대로 쓸 수 있다. 각 원점에서 실패가 발생한 시각부터 별도로 기간을 적용하려면 풀에 `passive_health=false`와 `fail_duration_ms`를 함께 지정한다. 기존 `fail_timeout_ms`는 빼야 한다. 기간과 `unhealthy_latency_ms`는 1~3,600,000ms, `max_fails`는 1~1,024회다. 상태 문자열 목록 `unhealthy_status`는 항목 순서와 중복을 보존한다. 기간이 없으면 나머지 세 키를 지정할 수 없다. [전체 예제와 경계값](proxy.md#업무-실패-기간과-재선택) · [설정 교체와 복구](operations.md#업무-실패에-따른-제외-확인)

재로드 전에 `kubio check -c site.toml`로 검사한다. 명시한 값이 잘못되면 설정 전체를 거절하고 실행 중인 세대를 유지한다. `fail_duration_ms`를 생략한 채 `passive_health=false`만 지정하면 업무 실패에 의한 제외가 꺼진다.

## 풀별 상태 점검

`[upstream.<이름>]`의 `health_path`가 능동 점검을 켠다. 생략하면 능동 점검을 보내지 않는다. [설정표와 전체 예제](proxy.md#능동-점검-정책)에서 유효 범위와 제외·복귀 순서를 확인한다. 아래 설정을 쓰려면 `health_path`가 필요하다.

- `health_timeout_ms`는 1~3,600,000 사이의 정수 밀리초다. 생략하면 기존 `header_timeout_ms`를 따른다. 일반 요청 시한은 그대로 유지된다.
- `health_fails`와 `health_passes`는 각각 제외에 필요한 점검 실패 횟수와 복귀에 필요한 점검 성공 횟수다. 둘 다 기본 1이며 1~65535 사이의 정수만 받는다.
- `health_counting`을 생략하거나 `"consecutive"`로 지정하면 결과가 연속으로 이어져야 한다. `"caddy_2_11_9"`를 명시하면 한 상태가 유지되는 동안 전환에 필요한 결과를 누적한다. 두 임계값이 모두 1이면 판정은 같다.
- `health_method`는 기본 `"GET"`이며 `"HEAD"`도 지원한다. `health_status`는 기본 `"2xx"`이며 `"204"` 같은 코드나 `"3xx"` 같은 계열 문자열을 받는다. `health_headers`는 기본으로 추가하지 않는다. 지정할 때는 허용된 이름에 한해 단일 정적 문자열을 넣는다.

모두 재로드할 수 있다. 풀 설정을 바꾸면 이전 제외 상태를 인계하지 않으므로 새 정책을 적용하기 전에 직접 원점의 응답을 확인한다. [예제 파일](../examples/m25/kubio.toml)은 Kubio의 연속 판정으로 작성했다. Caddyfile에서 한쪽이라도 2회 이상을 요구하면 [이식 도구](migrate-cli.md)는 기본 변환을 차단한다. [점검 순서별 차이](../bench/M26.md)를 확인한 뒤 지원 범위에서만 `--probe-counting caddy-2.11.9`로 누적 판정을 선택할 수 있다.

## 운영과 관측

`run`, `reload`, `cert reload`, `cert status`, `cert events`, `status`, `metrics`, `stop`에는 같은 `-c <파일>`을 지정한다. 관리 프로토콜은 `.kubio/<파일명>.sock`에서 한 줄 요청으로만 제공한다. 소유자 전용 디렉터리 0700과 소켓 0600을 사용한다. 같은 계정의 프로세스는 관리 권한을 가지므로 서비스별 전용 계정을 권장한다. 공개 HTTP 포트에 관리 경로는 없다.

`kubio cert status -c site.toml [--json] [--only-problems] [--check]`는 같은 소켓의 `status`를 읽는 전용 클라이언트다. [종료 코드와 운영 절차](operations.md#인증서-경보를-받았을-때)를 참고한다. `cert reload`와 달리 읽기 명령은 인증서 파일을 열지 않는다.

`kubio cert events -c site.toml [--host NAME] [--limit 1..256] [--after RUN:SEQ] [--json]`은 운영 중인 프로세스가 공유하는 최근 256건에서 조회한다. 기본 표시는 최근 20건이다. 새 TOML 항목이나 디스크 저장소는 필요 없다. [공백과 종료 코드](operations.md#지나간-인증서-경보-확인)를 확인한다.

`cert reload`는 이미 승인된 `site.tls.cert`·`site.tls.key` 파일만 다시 읽는다. 새 경로를 받지 않는다. 파일 내용만 바꿨을 때 [교체 절차](tls.md#수동-파일-교체)를 사용한다. `status.certificates`에 해당하는 [사이트별 상태](tls.md#사이트별-인증서-상태)와 최상위 `generation`을 함께 확인한다. `reload`와 `cert reload`는 같은 쓰기 순서를 사용한다.

재로드 명령은 직렬 처리한다. 시작과 같은 검증을 거쳐 새 리스너와 키를 준비하고 설정 참조를 교체한다. 실패하면 기존 설정을 유지한다. 같은 주소의 keep-alive와 HTTP/2·3 연결에는 다음 요청부터 새 경로가 적용된다. 주소를 없애면 해당 리스너의 연결을 종료하고 새 연결부터 새 TLS 정책을 사용한다. 기존 요청과 터널에는 유예 시간을 준다. `stop`은 종료 시작을 알리므로 프로세스 상태로 종료를 확인한다.

- `status`는 JSON, `metrics`는 Prometheus 텍스트 형식이다. 로컬 수집기로 `kubio metrics` 결과를 수집한다. 지표에 원문 URL이나 요청 ID를 넣지 않는다. 대상 번호는 이름을 정렬한 풀, 이후 설정 순서의 단일 풀 순이며 풀 안에서는 targets 순서다.
- 접근 로그는 요청 번호, 상태, 처리 시간(마이크로초), 응답 본문 바이트를 포함한다. 전송 계층에 넘긴 바이트를 센다. 전송 완료 확인이나 TLS 오버헤드는 포함하지 않는다. 응답 시작 전 취소되면 상태 0을 기록할 수 있다. 로그는 제한된 버퍼를 사용하는 최선형 전송이며 강제 종료 시 일부가 유실될 수 있다.
- TLS 만료, 정상 대상 수, 대상별 상태, 재로드 성공·실패, 활성 연결·요청, 상태 등급별 수와 로그 유실을 확인한다. PID와 무관한 영속 지표는 외부에서 보관한다.

### M21 운영 계약

새 TOML 키나 기본값 변경은 없다. [운영 절차서와 실제 지표](operations.md), [두 원점과 대조 서비스](../examples/operations.toml), [원점의 제외·복귀 조건](proxy.md)을 함께 본다. 접근 로그를 끄면 요청마다 로그를 남기지 않으며 health, reload, shutdown 운영 이벤트와 로컬 카운터는 계속 제공한다. 예전 JSON 소비자는 event를 먼저 확인하고 access에만 요청 필드를 요구해야 한다. 상태군은 응답이 종결될 때 한 번 증가하고 200 헤더 이후 본문 실패는 aborted로 분류한다. 101 응답 이후 터널은 별도로 추적한다.

제어 연결은 최대 16개를 동시에 처리하고 게시자는 한 번에 하나다. 준비 중 status와 metrics에는 최소 필드만 있다. 기동 중 변경 명령은 거절한다. 드레인 시작 후 게시를 거절하고 status와 metrics를 종료 전까지 제공한다. 진행 중인 이전 세대가 64개 이상이면 추가 재로드를 거절한다. 같은 주소에서 TLS 인증서와 ALPN은 연결 수립 때, 라우트와 원점은 요청 처리 시작 때 선택한다. 기존 인증 세션을 즉시 철회해야 할 때는 별도 연결 종료 조치가 필요하다.

재로드 시 기존 스트림은 교체 시점부터 grace_s 안에 완료하도록 한다. 응답 본문의 만료는 프레임을 처리할 때 적용한다. 흐름 제어 때문에 전송 계층이 본문을 읽지 않으면 개별 정리가 늦어질 수 있다. 프로세스 전체 종료는 별도 기한으로 진행한다. 강제 정리 후 작업 회수 최대 75ms, 마지막 로그 대기 최대 100ms 및 런타임 정리 최대 100ms의 여유를 고려한다. 이 값은 OS 스케줄링까지 포함한 실시간 보장이 아니다.
