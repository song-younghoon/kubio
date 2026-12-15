# 정적 파일과 압축

## 선택적 경로 정리

`files.canonical_uris = true`이면 파일 디스크립터로 직접 확인한 디렉터리 인덱스에는 끝 슬래시를 붙이고 일반 파일에는 불필요한 슬래시를 뺀다. 원래 이스케이프와 쿼리를 유지한 상대 Location과 빈 본문으로 308을 보낸다. 인덱스가 없으면 디렉터리 목록은 계속 숨긴다. 대체 파일에 도달한 경우 공개 URL을 바꾸지 않는다. 경로 재작성이나 접두사 제거와 결합하지 않는다. 기본 false에서는 기존 동작을 유지한다.

`[[site.route]]`의 `errors = { 404 = "missing asset" }`은 파일 처리의 404에만 적용된다. 리소스 경로에는 `try_files`를 두지 않고 SPA 경로를 마지막에 둔다. [계약 예제](../examples/m22/sites/)를 참조한다.

아래 사이트는 설정 파일 옆에 `public/index.html`이 있을 때 동작한다. 첫 경로에 일치하면 정적 파일 처리를 건너뛴다.

```toml
[server]
http_listen = "127.0.0.1:8080"

[[site]]
host = "localhost"
tls = "off"
compress = true

[[site.route]]
path = "/healthz"
respond = { status = 200, body = "ok" }

[[site.route]]
files = { root = "./public", index = "index.html", try_files = ["/index.html"] }
```

| 항목 | 기본값과 유효 범위 |
|---|---|
| `files.root` | 필수. 설정 파일 기준 상대 경로나 절대 경로로 읽을 수 있는 디렉터리를 지정한다. |
| `files.index` | 기본값은 `index.html`이다. 경로 구분자가 없는 파일명 하나만 허용한다. |
| `files.try_files` | 기본값은 빈 배열이다. 요청한 파일과 디렉터리 인덱스가 없을 때 순서대로 찾을 경로를 최대 16개 지정한다. 각 경로는 문서 루트를 기준으로 `/`부터 적는다. 변수 치환과 라우트 재매칭은 없다. |
| `site.compress` | 기본값은 `false`다. `true`이면 정적 파일, 고정 응답과 프록시 응답에 압축을 적용한다. |

네 항목 모두 재로드할 수 있다. 루트 디렉터리를 바꾸거나 루트로 연결한 심볼릭 링크의 대상을 바꾼 경우 재로드해야 한다. 루트 안의 파일은 요청할 때마다 새로 연다. 배포할 때는 별도 파일을 완성한 후 원자적으로 이름을 바꾼다. 열려 있는 파일을 직접 덮어쓰면 전송 중에 데이터가 바뀔 수 있다.

## 파일 선택과 격리

- GET과 HEAD만 지원한다. 그 외 메서드는 405, 읽기 권한 거부는 403, 경로 부재는 404다. 디렉터리 목록은 제공하지 않으며 끝 슬래시 정리는 기본적으로 꺼져 있다. 확장자로 MIME을 결정하며 알 수 없는 형식은 `application/octet-stream`으로 보낸다.
- 설정 경로를 준비할 때 운영자가 지정한 루트의 실제 디렉터리를 열어 둔다. Linux에서는 이 디렉터리의 파일 디스크립터를 기준으로 `openat2`의 `RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS`를 사용한다. Linux 5.6 이상에서 해당 시스템 호출을 허용해야 한다. 루트 안의 심볼릭 링크는 대상이 내부 파일이어도 거절한다. 디렉터리 인덱스와 사전 압축 파일에도 같은 정책을 적용한다.
- UTF-8로 디코딩할 수 없는 URL, 점 경로, 역슬래시, 제어 문자, 중복 슬래시, 인코딩한 슬래시, `.kubio` 경로 요소는 허용하지 않는다. 문서 루트 안에는 공개할 파일만 두어야 한다. 하드 링크와 하위 마운트, `.env` 같은 다른 숨김 파일도 읽기 권한이 있으면 노출될 수 있다.
- SPA 대체 경로는 같은 파일 처리기 안에서 선택한다. 보호한 파일을 공개 라우트의 대체 경로나 인덱스로 지정하지 않는다. 필요하면 보호 대상에 별도 문서 루트를 사용한다.

## 조건부 요청과 압축

- 파일의 장치, inode, 변경 시각, 길이와 인코딩에 따라 ETag를 생성한다. 동적 압축에는 약한 ETag를 사용한다. `If-Match`, `If-Unmodified-Since`, `If-None-Match`, `If-Modified-Since`를 [RFC 9110의 우선순위](https://www.rfc-editor.org/rfc/rfc9110.html#section-13.2.2)에 따라 평가한다. 전제조건 실패는 412, 캐시 재사용은 304다.
- 단일 바이트 범위, 접미 범위와 `If-Range`를 지원한다. 206과 416에는 `Content-Range`가 있다. 다중 범위는 무시한다. 범위 요청은 원본을 우선하며 원본 인코딩을 거부한 클라이언트에는 가능한 전체 압축 표현을 보낸다.
- `Accept-Encoding`의 q값에 따라 선택하며 동률이면 zstd를 우선한다. 헤더가 없으면 원본을 보낸다. 압축을 켰을 때 `Vary: Accept-Encoding`을 사용한다. 원본과 사용 가능한 인코딩을 모두 거부한 정적 파일 요청은 406이다.
- 정적 파일은 선택한 인코딩에 따라 `.zst` 또는 `.gz`가 붙은 파일을 먼저 확인한다. 원본보다 오래된 파일은 무시한다. 사전 압축 파일이 원본과 같은 데이터를 담는지 빌드 시 확인해야 한다. 서버는 내용을 풀어 비교하지 않는다.
- 동적 압축은 텍스트, JSON, XML, JavaScript, WebAssembly 등에서 길이가 512바이트 이상이거나 길이를 미리 알 수 없을 때 적용한다. 원본을 거부하면 최소 크기를 적용하지 않는다. 이미 인코딩된 응답, SSE, `no-transform`, 부분 응답에는 추가 압축을 하지 않는다. 프록시 응답을 동적으로 압축할 때 원본의 ETag와 Content-Length를 제거한다.
- 파일은 64 KiB 단위로 읽는다. 조건과 범위가 없는 GET에서 동적으로 압축하지 않는 16 KiB 이하 파일은 조회와 읽기를 한 번의 작업으로 끝낸다. 동적 압축은 입력 프레임을 최대 64 KiB씩 처리하며 동시에 최대 32개 응답에 적용한다. 동시 한도를 넘는 압축 요청은 503으로 거절한다. 사용자 입력과 비밀값을 함께 담는 페이지는 압축을 끄고 운영하는 것이 좋다.

## 검증

```sh
cargo test --locked files::
cargo build --locked
KUBIO="${CARGO_TARGET_DIR:-target}/debug/kubio" python3 tests/files.py
```

통합 검증은 Python 3.14의 `compression.zstd` 또는 `zstd` 명령을 사용한다. 동작 비교 자료는 Caddy의 [file_server](https://caddyserver.com/docs/caddyfile/directives/file_server)와 [encode](https://caddyserver.com/docs/caddyfile/directives/encode) 문서다.
