# 업스트림 설정과 장애 처리

[두 백엔드 예제](../examples/local.toml)의 `[upstream.api]` 설정을 기준으로 설명한다. `route.upstream = "api"`처럼 같은 이름으로 참조하면 풀과 한도를 공유한다. 사이트 또는 경로의 `proxy`는 기본값을 쓰는 별도 단일 대상 풀이다. 모든 항목은 재로드 가능하며 풀은 새로 만든다.

| 항목 | 기본값 | 의미와 범위 |
|---|---|---|
| `targets` | 필수 | 중복 없는 HTTP, HTTPS, h2c 원점 1~256개. 사용자 정보, 경로, 쿼리, 프래그먼트 금지. 포트 생략 시 HTTP·h2c 80, HTTPS 443 |
| `balance` | `"round_robin"` | 선언 순서대로 순환. `"least_conn"`은 대상별 진행 중인 요청 수가 가장 적은 곳을 선택하고 동률이면 순환 |
| `ca_file` | WebPKI 공개 루트 | 설정 파일 기준 PEM CA 묶음. 지정한 경우 해당 CA만 신뢰. HTTPS 대상 필요 |
| `health_path` | 없음 | 지정하면 대상마다 시작 시점부터 절대 경로에 GET 요청. 응답 헤더가 2xx이면 복귀 |
| `health_interval_ms` | 5000 | 한 점검을 마친 후 다음 점검까지 대기 |
| `fail_timeout_ms` | 5000 | 능동 점검이 없을 때 오류 대상 제외 시간 |
| `connect_timeout_ms` | 3000 | DNS, TCP, TLS를 포함한 연결 시한 |
| `header_timeout_ms` | 30000 | 풀에서 요청을 시작한 후 첫 최종 응답 헤더까지의 시한. 연결과 업로드 시간도 포함 |
| `idle_timeout_ms` | 60000 | 응답 본문을 읽는 중 다음 프레임 대기, 풀의 유휴 연결, WebSocket 유휴 시간 |
| `max_in_flight` | 128 | 대상별 일반 요청 1~65536개. 응답 본문 종료·취소 또는 WebSocket 종료 때 슬롯 반환 |
| `max_idle` | 16 | 전송 방식별 원점당 유휴 연결 0~65536개. 0은 재사용 중지 |
| `max_queue` | 0 | 풀이 모두 바쁠 때 추가 대기 0~65536건. 0은 즉시 거절 |
| `queue_timeout_ms` | 250 | 대기열의 최대 대기 시간. FIFO 보장 없음 |
| `retries` | 0 | 추가 시도 0~8회 |
| `retry_budget_ms` | 5000 | 재시도 가능한 요청에만 적용. 첫 시도와 큐 대기를 포함한 전체 시간 |

시간은 모두 밀리초 정수이며 1~3600000까지 허용한다. HTTP/2도 스트림 한 개를 진행 중인 요청 한 개로 센다. 소켓 하나에서 여러 스트림이 동시에 진행될 수 있다. 능동 점검은 대상당 추가로 최대 한 건만 진행한다. 헤더 한도는 업스트림 연결마다 HTTP/1 버퍼 64 KiB와 HTTP/2 헤더 목록 64 KiB로 고정했다.

## 동작과 한계

- 연결·통신 오류, 응답 헤더 시한 초과 및 5xx 응답이 오면 대상을 제외한다. 능동 점검을 켜면 성공한 점검만 복귀시킨다. 대상을 처음 사용할 때는 점검 결과를 기다리지 않는다. 모든 대상이 비정상이거나 대기 한도를 넘으면 503, 연결 실패는 502, 헤더 시한 초과는 504다. 전송 도중에는 상태 코드를 바꾸지 않고 스트림을 종료한다.
- 본문이 처음부터 끝난 GET, HEAD, OPTIONS만 재시도한다. 첫 응답 전의 통신 오류 또는 헤더 시한 초과에만 적용한다. 업스트림이 보낸 5xx 응답, POST, 업그레이드는 재시도하지 않는다. [hyper-util의 자동 재전송](https://docs.rs/hyper-util/0.1.22/hyper_util/client/legacy/struct.Builder.html#method.retry_canceled_requests)도 껐다.
- HTTP는 HTTP/1.1, `h2c://`는 사전 협의한 평문 HTTP/2, HTTPS는 ALPN을 사용한다. TLS는 대상 호스트 이름과 인증서 체인을 검증한다. 수신부와 같은 rustls ring 공급자를 사용하며 양자 내성 키 교환은 제공하지 않는다. 단방향 평문 대체 연결은 시도하지 않는다.
- `Host` 또는 `:authority`는 업스트림 주소다. 원래 호스트는 `X-Forwarded-Host`로 전달한다. 외부의 `Forwarded`, `X-Forwarded-*`, `X-Real-IP`, `True-Client-IP`, `CF-Connecting-IP`는 제거한다. `X-Forwarded-For`와 `X-Forwarded-Proto`는 실제 연결로부터 만든다. 신뢰할 전단 프록시 범위 설정은 지원하지 않는다.
- [RFC 9110의 연결 전용 헤더 규칙](https://www.rfc-editor.org/rfc/rfc9110.html#section-7.6.1)에 따라 양방향으로 `Connection`에 나열된 필드를 제거한다. WebSocket은 HTTP/1.1 업그레이드만 지원한다. HTTP/1.1 트레일러는 선언된 필드와 수신자의 `TE: trailers`에 의존한다. gRPC는 양쪽에서 HTTP/2를 사용한다.
- 풀 폐기 시 능동 점검은 취소한다. 재로드 또는 정상 종료를 시작하면 기존 WebSocket은 `server.limits.grace_s` 동안 계속 통신할 수 있다. 유예 시간이 끝나면 소켓을 닫으므로 클라이언트의 재연결 처리가 필요하다. 유휴 시간 제한은 유예 기간에도 적용한다.

## 검증

빌드 후 `KUBIO`에 실행 파일 절대 경로를 지정한다. `python3 tests/proxy.py`는 Linux에서 예제 B를 원문 그대로 실행한다. 8080·9001·9002가 사용 중이면 Bubblewrap으로 별도 네트워크 네임스페이스를 만든다. 대용량 전송 테스트는 양방향으로 각각 32 MiB를 전송하고 서버 RSS 증가가 16 MiB 미만인지 검사한다.

`python3 tests/proxy_grpc.py`는 OpenSSL과 Python grpcio가 필요하다. 테스트 전용 CA를 만들고 양방향 스트림에서 첫 응답을 확인한 뒤 두 번째 요청을 보낸다. 신뢰하지 않는 CA와 서버 이름 불일치 시 거절도 확인하므로 두 번의 의도된 TLS 실패 로그가 나올 수 있다.
