# Caddy 2에서 단계적으로 옮기기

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
		health_interval 5s
	}
}
```

```toml
[server]
http_listen = "127.0.0.1:8080"

[upstream.api]
targets = ["http://127.0.0.1:9001", "http://127.0.0.1:9002"]
balance = "round_robin"
health_path = "/healthz"

[[site]]
host = "localhost"
tls = "off"

[[site.route]]
upstream = "api"
```

원래 호스트는 `X-Forwarded-Host`로 확인한다. Kubio가 보내는 `Host`는 업스트림 주소다. 장애 제외 기준과 재시도 가능 메서드는 [프록시 설정](proxy.md)을 따른다.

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
