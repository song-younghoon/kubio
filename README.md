# Kubio

Linux x86_64에서 동작하는 Rust 웹 서버와 리버스 프록시다. 기본 배포 단위는 `kubio` 실행 파일 하나다. TOML로 사이트를 구성하고 HTTP/1.1, HTTPS, HTTP/2, 선택적 HTTP/3으로 같은 경로 규칙을 사용한다. Caddy는 비교할 때만 필요하다.

## 첫 실행

Rust stable, C 컴파일러, Python 3이 필요하다. 저장소 루트의 Bash에서 아래 명령으로 실제 백엔드와 서버를 임시 포트에 띄우고 검증한 뒤 자동으로 정리한다.

```bash
./scripts/smoke.sh
```

직접 실행할 때는 다음 명령을 사용한다. `source`는 빌드 디렉터리와 바이너리 경로를 현재 셸에 설정한다. 이미 쓰는 포트라면 예제의 `http_listen`을 변경한다.

```bash
source scripts/env.sh
cargo build --release --locked
"$KUBIO" --version
"$KUBIO" check -c examples/hello.toml
"$KUBIO" run -c examples/hello.toml &
server_pid=$!
curl --noproxy '*' --retry 5 --retry-connrefused -fsS http://localhost:18080/healthz
curl --noproxy '*' -fsS http://localhost:18080/
"$KUBIO" status -c examples/hello.toml
"$KUBIO" reload -c examples/hello.toml
"$KUBIO" metrics -c examples/hello.toml
"$KUBIO" stop -c examples/hello.toml
wait "$server_pid"
```

첫 요청은 `ok`, 둘째는 `Hello from Kubio`가 포함된 HTML을 반환한다. 제어 명령에는 실행 중인 서버와 같은 설정 파일 경로를 사용한다. `run`의 표준 오류에 선택적 JSON 접근 로그가 출력된다. `SIGTERM`과 `SIGINT`도 정상 종료를 시작한다.

[두 백엔드와 정적 사이트](examples/local.toml)는 8080·9001·9002 포트를 사용한다. `source scripts/env.sh`와 release 빌드 후 `python3 tests/proxy.py`로 백엔드 생성, 장애·복구, 정리까지 실행할 수 있다. 포트가 이미 사용 중이면 Bubblewrap과 네트워크 네임스페이스가 필요하다. [단일 도메인](examples/domain.toml)은 예약 도메인을 사용한다. 실제 공개 이름으로 실행하면 공인 인증서 주문이 시작될 수 있으므로 [HTTPS 운영 안내](docs/tls.md)를 먼저 확인한다.

## 배포 파일

현재 작업 폴더에는 검증한 Linux x86_64 바이너리 `dist/kubio`와 체크섬이 있다. 이 파일들은 Git에서 제외한다. 새로 복제한 저장소에서는 위 release 빌드 후 다음 명령으로 같은 구조를 만든다.

```bash
install -Dm755 "$KUBIO" dist/kubio
sha256sum dist/kubio > dist/SHA256SUMS
sha256sum -c dist/SHA256SUMS
```

## 전체 검증

OpenSSL, HTTP/2 지원 curl, zstd CLI 또는 Python 3.14 이상, Python 가상환경이 필요하다. 아래 예는 `uv`를 사용한다.

```bash
source scripts/env.sh
uv venv "$KUBIO_WORK/venv"
uv pip install --python "$KUBIO_WORK/venv/bin/python" -r tests/requirements.txt
source "$KUBIO_WORK/venv/bin/activate"
./scripts/check.sh
```

기본 빌드와 `--no-default-features` 빌드를 모두 점검한다. [Pebble 준비 절차](docs/tls.md#자동-검증)에 따라 두 실행 파일의 환경 변수를 설정하면 `./scripts/check.sh --pebble`로 ACME 검증도 추가한다. 자체 로컬 CA를 시스템 신뢰 저장소에 등록할 필요가 없다. 예제 상태와 키가 생성되는 `.kubio/`는 공유하지 않는다.

## 운영 자료

- [진행 상황과 다음 검증](STATUS.md) · [개발 원문](docs/Rust_Web_Server_Codex_Prompt.md) · [설계 결정](docs/design.md)
- [설정 참조](docs/config.md) · [정적 파일](docs/files.md) · [프록시](docs/proxy.md) · [인증서](docs/tls.md)
- [호환성 표](docs/compatibility.md) · [Caddy에서 전환과 복귀](docs/migration.md) · [성능 조건과 결과](bench/README.md)
