# Caddy 2에서 단계적으로 옮기기

[오프라인 이식 도구](migrate-cli.md)로 먼저 분석한다. 다중 백엔드 예제는 M24 생성물이며 나머지 수동 설정은 독립 대조용이다. [M24](../bench/M24.md)부터 [M25](../bench/M25.md)와 [M26](../bench/M26.md)까지 사이트 파일은 추가 매핑 없이, 인증 스트림은 루프백 리스너를 지정해 변환했다.

## 인증 프록시 이전

[M27 도구와 합성 예제](migrate-cli.md#두-계정으로-변환과-차단-확인하기)로 수동 TLS, 고정 계정, 자격 제거와 선택적 사용자 ID 전달을 대조한다. [원점 수신과 계정 교체](../bench/M27.md), [운영 복구 절차](operations.md#basic-계정-교체와-복구)도 확인한다. 인증이 적용되는 경로와 공개 기본 경로에서 각각 원점 도달 여부를 검증한 뒤 계정 전환을 판단한다.

## 검증한 세 서비스 조합

[기능 ID와 차이](m22-matrix.md) · [JSON](m22-matrix.json) · [검산과 재현](../bench/results/m22/reproduce.md). 아래 설정은 운영 데이터를 쓰지 않는 합성 사이트다. 포트 자리표시자와 인증 시험값을 그대로 운영에 쓰지 않는다.

| 서비스 | 실제 설정 쌍 | 이식 전 확인 |
|---|---|---|
| SPA와 API | [Caddy](../examples/m22/sites/Caddyfile.in) · [TOML](../examples/m22/sites/kubio.toml.in) | `spa.test`에서 `/api/*`는 descendants_only와 strip_prefix로 접두어를 제거한다. `/api`는 별도 정확 매칭으로 유지한다. `/apix`만 SPA로 가는지, 원점 404와 누락 자원 404가 서로 다른지 확인한다. |
| 다중 호스트 | 같은 파일의 `rules.test`와 `other.test` | Caddy가 정렬한 `/priority`와 route가 명시한 `/explicit`을 최종 실행 순서로 각각 옮긴다. `/submit`의 POST와 헤더·쿼리, Host 포트, 본문, 두 쿠키를 원점과 응답에서 대조한다. |
| 인증과 스트리밍 | [Caddy](../examples/m22/streams/Caddyfile.in) · [TOML](../examples/m22/streams/kubio.toml.in) | 인증을 모든 선택 경로에 적용하고 원점으로 자격 증명이 넘어가지 않게 한다. 401, 기존 SSE·터널·gRPC 유지, 취소 후 반납, 새 설정 요청과 롤백을 시험한다. |

[Caddy 기본 순서](https://caddyserver.com/docs/caddyfile/directives), [매처](https://caddyserver.com/docs/caddyfile/matchers), [handle_path](https://caddyserver.com/docs/caddyfile/directives/handle_path)의 실제 변환 결과를 먼저 확인한다. Kubio는 선언 순서대로 처음 일치한 하나를 실행한다. API와 인증이 필요한 경로에서 대소문자 처리도 일관되게 지정한다. 일반 문자열 패턴이나 정규식, 조건식의 의미를 보장할 수 없다면 변환을 중단한다. [프록시](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)로 보내는 Host와 원점 접속 주소를 분리해 검토한다. 백엔드가 공개 Host로 테넌트를 고른다면 평문 HTTP 풀에서만 `preserve_host`를 선택한다. [일반 구성 패턴](https://caddyserver.com/docs/caddyfile/patterns)을 그대로 옮길 수 있다고 가정하지 않는다.

아래 단순 예제는 기능별 출발점이다. 실제 이식 판정은 위 계약별 설정과 원장을 기준으로 한다.

각 절에서 Caddyfile과 같은 용도의 Kubio 설정을 차례로 제시한다. 첫 네 사례에서는 개발용 HTTP 주소만 열며, 실제 실행 시에는 한 서버씩 선택한다. 각 서버는 설정 파일이 있는 디렉터리에서 시작한다고 가정한다. Kubio의 상대 경로 기준은 항상 설정 파일이다. 모든 TOML 예제는 `tests/docs.py`에서 `kubio check`로 확인한다. Caddy가 있으면 Caddyfile도 `caddy adapt`로 검사한다.

| 구성 | Caddy 2 | Kubio |
|---|---|---|
| [정적 사이트](#정적-사이트) | `root`, `file_server`, `encode` | `files`, `compress` |
| [SPA와 API](#spa와-api) | `handle`, `try_files` | `path_prefix`와 마지막 파일 경로 |
| [다중 백엔드](#다중-백엔드) | `lb_policy`, `health_uri` | 이름 있는 `upstream` |
| [WebSocket](#websocket) | `reverse_proxy` | HTTP/1.1 프록시 경로 |
| [자동 HTTPS](#자동-https) | 공개 사이트 주소 | 기본 TLS 정책 |

## 정적 사이트

```caddyfile
http://localhost:8080 {
	bind 127.0.0.1
	root * ./public
	encode zstd gzip
	file_server
}
```

```toml
[server]
http_listen = "127.0.0.1:8080"

[[site]]
host = "localhost"
tls = "off"
compress = true

[[site.route]]
files = { root = "./public" }
```

디렉터리 끝 슬래시, 인덱스, 심볼릭 링크, 압축과 다중 범위 처리에 차이가 있다. [파일 정책](files.md)을 확인한다.

## SPA와 API

```caddyfile
http://localhost:8080 {
	bind 127.0.0.1
	@api path /api /api/*
	handle @api {
		reverse_proxy 127.0.0.1:9001
	}
	handle {
		root * ./public
		try_files {path} /index.html
		file_server
	}
}
```

```toml
[server]
http_listen = "127.0.0.1:8080"

[[site]]
host = "localhost"
tls = "off"

[[site.route]]
path_prefix = "/api"
proxy = "http://127.0.0.1:9001"

[[site.route]]
files = { root = "./public", try_files = ["/index.html"] }
```

두 서버 모두 `/api`와 `/api/users`를 전달한다. Kubio에서 백엔드가 `/users`를 기대하면 같은 경로에 `strip_prefix = true`를 추가한다. 파일 대체 경로에는 공개 파일만 둔다.

## 다중 백엔드

```caddyfile
http://localhost:8080 {
	bind 127.0.0.1
	reverse_proxy 127.0.0.1:9001 127.0.0.1:9002 {
		lb_policy round_robin
		health_uri /healthz
		health_interval 50ms
		health_timeout 500ms
	}
}
```

```toml
[server]
http_listen = "127.0.0.1:8080"

[upstream.pool_1]
targets = ["http://127.0.0.1:9001", "http://127.0.0.1:9002"]
balance = "round_robin"
health_path = "/healthz"
health_interval_ms = 50
health_timeout_ms = 500

[[site]]
host = "localhost"
tls = "off"

[[site.route]]
preserve_host = true
upstream = "pool_1"
```

[위 입력](../examples/m24/Caddyfile)을 변환한 결과다. 일반 요청은 `preserve_host = true`로 수신 Host를 유지하고 점검은 원점 주소를 Host로 사용한다. 장애 제외 기준과 재시도 가능 메서드는 [프록시 설정](proxy.md)을 따른다.

[점검 정책 예제](../examples/m25/Caddyfile)는 전용 헤더를 넣어 `HEAD /ready`를 보내고 204만 성공으로 센다. 성공·실패 기준이 각각 1회라 자동 이식할 수 있다. 한쪽이라도 2회 이상이면 `kubio-migrate compare`로 [전환 시점 차이](migrate-cli.md#상태-점검-이식)를 먼저 검토한다. Caddy 2.11.9의 횟수 집계만 선택하려면 `--probe-counting caddy-2.11.9`를 명시한다. 점검 결과가 섞일 때 대상별 상태와 각 원점이 실제 받은 일반 요청을 함께 대조한다.

## WebSocket

```caddyfile
http://localhost:8080 {
	bind 127.0.0.1
	reverse_proxy /chat 127.0.0.1:9001
}
```

```toml
[server]
http_listen = "127.0.0.1:8080"

[[site]]
host = "localhost"
tls = "off"

[[site.route]]
path = "/chat"
proxy = "http://127.0.0.1:9001"
```

HTTP/1.1 Upgrade를 사용한다. 장기 연결은 재로드 또는 종료 유예 시간이 지나면 끊어질 수 있다. 클라이언트 재접속과 메시지 재동기화를 점검한다. HTTP/2 확장 CONNECT는 지원하지 않는다.

## 자동 HTTPS

```caddyfile
app.example.com {
	reverse_proxy 127.0.0.1:3000
}
```

```toml
[[site]]
host = "app.example.com"
proxy = "http://127.0.0.1:3000"
```

예약 도메인 설정은 파서 검사에 사용한다. Kubio에서는 예약 이름을 로컬 CA로 처리한다. 실제 공개 도메인으로 바꾸고 서버를 실행하면 공인 CA 계정 등록과 인증서 주문이 시작될 수 있다. [TLS 정책과 약관](tls.md)을 먼저 확인한다. Caddy 인증서 저장소는 자동으로 가져오지 않는다.

## 전환과 복귀 절차

1. Caddy 버전, 활성 모듈, 설정, 인증서 갱신 방식, 접근 권한과 기존 p99·오류율을 기록한다. DNS-01, PHP-FPM, 동적 탐색 또는 신뢰 프록시 처리가 필요하면 해당 사이트는 유지한다.
2. 도메인마다 실제 URL과 경계 경로, 인증 성공·거절, POST, Range, SSE, WebSocket, gRPC의 기대 응답을 정한다. 요청을 재생할 때 쓰기 작업을 복제하지 않는다. 대상 서버가 준비된 테스트용 백엔드를 사용한다.
3. 별도 주소에서 전용 계정과 영속 상태 디렉터리로 기동한다. `check`는 소켓 충돌이나 DNS, 방화벽, CA 발급 가능 여부를 판정하지 않는다. 검증된 수동 체인 또는 격리 CA로 SNI와 ALPN, `curl --resolve` 응답, 모니터링과 롤백을 점검한다.
4. 전환 승인을 받은 운영자는 이전 서버를 유지한 채 외부 분배기에서 작은 비율로 시작한다. 인증서 발급 주체와 검증 경로를 한 곳으로 고정한다. 지연·실패율·유휴 메모리·인증 실패·업스트림 제외·인증서 만료를 단계별로 비교한다. DNS로 전환한다면 사전에 TTL과 캐시 잔존 시간을 고려한다.
5. 응답 불일치, 중복 처리, 인증서 오류 또는 서비스 예산 초과가 보이면 분배 비율이나 DNS를 이전 주소로 되돌린다. 기존 Caddy의 상태와 인증서 체인을 확인하고 잔여 연결을 기다린 다음 Kubio를 `stop`한다. 이전 설정과 키, 관측 자료는 보존한다.

이 저장소의 모든 실험은 로컬에서 실행했다. 실제 트래픽 전환과 복귀는 별도 운영 절차다.
