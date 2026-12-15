# HTTPS 운영과 검증

## 키 교환

서버의 수신 TLS 정책에 X25519MLKEM768이 포함된다. 기존 클라이언트는 공통으로 지원하는 클래식 그룹을 사용할 수 있다. 인증서나 프록시의 업스트림 CA 설정을 바꿀 필요는 없다. 클라이언트의 제안에 따라 실제 선택 그룹과 추가 왕복 여부가 다르다. [M7 비교](../bench/M7.md)에서 TLS 1.3과 HTTP/1.1을 함께 검증했다.

## 로컬 시작

다음 설정을 `local.toml`에 저장한다. 설정 파일이 있는 디렉터리에 서버 계정의 쓰기 권한이 필요하다.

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
| `site.tls = { cert = "chain.pem", key = "key.pem" }` | 설정 파일 기준 PEM 체인과 개인 키. 시작 및 재로드 때 키 일치, 리프 유효 기간과 DNS SAN 확인. 체인은 리프부터 중간 인증서 순으로 설치 |
| `site.tls = "off"` | HTTP 전용. 해당 이름에 TLS 라우팅을 허용하지 않음 |
| `server.acme.challenge` | 기본 `"http-01"`, 대안 `"tls-alpn-01"`. 한 번에 한 방식만 사용 |
| `server.acme.directory`, `server.acme.ca_cert` | 기본은 둘 다 생략. 격리 테스트에서만 `"https://127.0.0.1:14000/dir"` 형식의 주소와 Pebble API용 PEM 신뢰 루트를 함께 지정. 포트는 1–65535. 이때 `.test` 이름도 해당 로컬 CA에 주문 |

로컬·예약 이름은 `localhost`, `local`, `localdomain`, `test`, `internal`, `invalid`, `example`, `example.com`, `example.net`, `example.org`, `arpa`, `onion`과 각각의 하위 이름이다. 사설 DNS에서 다른 접미사를 사용한다면 `tls = "local"`을 지정한다. TLS는 SNI를 요구하므로 IP 주소만 지정한 사이트는 `tls = "off"`가 필요하다. 와일드카드는 한 레이블만 일치하며 공개 DNS 와일드카드는 수동 인증서를 사용한다. DNS-01은 지원하지 않는다.

이 표의 값은 재로드할 수 있다. 새 TLS 설정은 새 핸드셰이크부터, 라우팅은 기존 연결의 다음 요청부터 적용한다. 유효한 인증서가 없거나 SNI가 일치하지 않으면 핸드셰이크를 거절한다. SNI와 HTTP 호스트가 다르면 421을 반환한다. ALPN은 h2와 http/1.1을 지원한다. [TLS-ALPN-01](https://www.rfc-editor.org/rfc/rfc8737.html) 검증용 인증서는 전용 ALPN만 제안한 검증 연결에서만 사용하며 HTTP 요청을 받지 않는다.

## 발급과 갱신

공개 이름의 자동 HTTPS로 서버를 실행하면 [Let's Encrypt 약관](https://letsencrypt.org/repository/)에 동의하는 계정 등록 요청을 보낸다. 운영자는 실행 전에 약관과 도메인 관리 권한을 확인해야 한다. `check`에서는 네트워크 요청이나 키 생성을 하지 않는다. 외부 DNS A·AAAA가 이 서버를 가리키고 검증 방식에 맞춰 외부 TCP 80 또는 443이 리스너에 도달해야 한다. [Caddy 자동 HTTPS](https://caddyserver.com/docs/automatic-https)와 달리 보조 발급 기관이나 챌린지 자동 전환은 없다.

- 설정 디렉터리의 `.kubio/tls/` 아래에 0700 디렉터리와 0600 파일을 사용한다. 전용 계정으로 실행하고 상태 디렉터리를 웹 루트 밖의 영속 볼륨에 두며 암호화한 백업을 유지한다.
- 로컬 루트는 3,650일, 로컬 리프는 365일 유효하다. 루트 교체와 재등록은 운영자 책임이다. 수동 인증서도 운영자가 교체한 뒤 재로드한다.
- 자동 리프는 유효 기간의 마지막 1/3에 진입할 때 갱신한다. 갱신을 시작하는 시점은 만료 30일 전보다 빠르지 않다. 새 인증서의 이름·용도·유효 기간과 개인 키를 검사하며 공개 CA 발급 응답은 WebPKI 신뢰 루트로 체인도 검증한다. 원자적 파일 교체가 끝난 뒤 메모리의 인증서를 바꾼다. 실패하면 여전히 유효한 인증서를 유지한다.
- ACME 주문은 최대 4개 동시 실행, 한 번에 최대 120초다. 실패 후 5초부터 두 배씩 최대 3,600초까지 대기한다. 같은 설정을 재로드하면 진행 중인 주문과 대기를 공유한다. 호스트별 파일 잠금과 계정 쓰기 잠금을 사용한다. 여러 인스턴스의 저장소 공유는 지원하지 않는다.
- `kubio status`의 `certificate_expires_seconds`는 가장 이른 리프 만료 Unix 시각이다. TLS를 쓰지 않거나 발급 대기 중인 사이트가 있으면 0이다. 표준 오류의 `acme_error` 사건에는 호스트, 실패 단계와 재시도 대기 초를 기록한다. ACME 응답 원문과 키는 기록하지 않는다.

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
