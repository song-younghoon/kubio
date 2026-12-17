# Kubio

Linux x86_64에서 동작하는 Rust 웹 서버와 리버스 프록시다. 기본 배포 단위는 `kubio` 실행 파일 하나다. TOML로 사이트를 구성하고 HTTP/1.1, HTTPS, HTTP/2, 선택적 HTTP/3으로 같은 경로 규칙을 사용한다. Caddy, NGINX OSS, Traefik Proxy는 비교할 때만 필요하다.

[설치와 첫 실행](#첫-실행) · [첫 HTTPS 사이트](docs/tls.md#로컬-시작) · [장애 확인](docs/operations.md#지나간-인증서-경보-확인) · [인증서 교체](docs/tls.md#수동-파일-교체) · [설정 참조](docs/config.md)

| 필요한 작업 | 시작할 곳 |
|---|---|
| 내 서비스에 맞는지 판단하기 | [사용 사례 67개](bench/M35-features.md) · [M35 종합 평가](bench/M35.md) · [오프라인 보고서](bench/M35.html) |
| 사이트와 원점 풀의 메모리 예상하기 | [운영 중 측정 방법](docs/operations.md#상주-메모리-확인) · [M36 실측과 후보 보류 근거](bench/M36.md) · [오프라인 표](bench/M36.html) |
| 전단 뒤의 주소별 주문 제한 검토 | [M37 후보 실습](examples/m37/README.md) · [채택 보류 근거](bench/M37.md) · 현행판 미지원 |
| 주문 원점 장애와 설정 원복 연습하기 | [시험 환경](bench/results/m35/reproduce.md)을 준비하고 [HTTPS 주문 실습](examples/m35/README.md)을 실행한다. 부하 측정은 별도 명령이다. |
| 내 컴퓨터에서 HTTPS 열기 | [루프백 설정](docs/tls.md#로컬-시작)으로 실행한 뒤 `curl --cacert`에 로컬 루트만 지정한다. |
| 지금 조치할 사이트 찾기 | `kubio cert status -c site.toml --only-problems --check`로 현재 위험과 조치를 본다. |
| 밤사이 끝난 장애 확인 | `kubio cert events -c site.toml --limit 256`으로 보관 범위와 당시 사이트·시각·원인을 본다. [한 명령 실습](examples/m34/README.md) · [실측](bench/M34.md) |
| Caddyfile을 이식하기 | [오프라인 CLI](docs/migrate-cli.md)로 먼저 변환이 막히는 위치와 이유를 확인한다. |

운영 트래픽 전환은 독립 호스트에서 고정 부하 지연과 동시성 128 처리량을 재검증할 때까지 보류한다.

## 첫 실행

Rust 1.100.1, C 컴파일러, CMake, Python 3이 필요하다. rustup 사용 시 [프로젝트 버전](rust-toolchain.toml)을 자동 선택한다. `rustup toolchain install --no-self-update`로 미리 설치해도 된다. 사용자 기본 채널은 변경할 필요가 없다. 저장소 루트의 Bash에서 아래 명령으로 실제 백엔드와 서버를 임시 포트에 띄우고 검증한 뒤 자동으로 정리한다.

```bash
./scripts/smoke.sh
```

직접 실행할 때는 다음 명령을 사용한다. `source`는 빌드 디렉터리와 바이너리 경로를 현재 셸에 설정한다. 직접 요청에는 curl이 필요하다. 이미 쓰는 포트라면 예제의 `http_listen`과 아래 curl 주소의 포트를 함께 변경한다.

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

`dist/kubio`와 체크섬은 과거 로컬 빌드일 수 있다. M34에 사용한 Linux x86_64 일반판은 로컬 `dist/m34/kubio`다. M22.5 기준선은 `dist/m22_5/kubio-X`에 분리해 두었다. 이 파일들은 Git에서 제외한다. 새로 복제한 저장소에서는 위 release 빌드 후 다음 명령으로 같은 구조를 만든다.

```bash
install -Dm755 "$KUBIO" dist/kubio
sha256sum dist/kubio > dist/SHA256SUMS
sha256sum -c dist/SHA256SUMS
```

## 인증서 운영과 장애 대응

**새 TLS 연결이 끊기기 전에** · `kubio cert status -c site.toml --only-problems --check`로 지금 조치할 사이트와 이유를 확인한다. [첫 경보 대응](docs/operations.md#인증서-경보를-받았을-때) · [10초 수동 실습](examples/m33/README.md) · [Prometheus 수집과 경보](examples/m33/monitor/README.md) · [실제 만료·복구 시각](bench/M33.md)

**인증서만 교체하기** · `kubio status -c site.toml`에서 사이트별 제공 상태와 만료·재시도 시각을 확인하고 `kubio cert reload -c site.toml`로 활성 설정의 수동 인증서 묶음을 교체한다. 라우팅 세대와 원점 제외 기록은 유지된다. [일회용 교체 실습](examples/m32/README.md) · [자동 HTTPS와 복구](docs/tls.md#사이트별-인증서-상태) · [M32 검증](bench/M32.md)

[수집 공백 실습](examples/m34/monitor/README.md)에서는 현재 경보와 종료된 사건, 덮어쓰기와 재시작, 수집 실패를 따로 확인한다.

[M21 로컬 복구 리허설](bench/M21.md) · [운영자 절차와 지표](docs/operations.md) · [예제](examples/operations.toml) · [장애 타임라인](bench/results/m21/rehearsal.svg). 복구와 재로드를 현재 일반판에 반영했다. 고정 부하 지연의 후속 대조는 M22에 기록했다.

## 인증과 원점 라우팅

**점검이 정상인데 주문이 실패할 때** · [설치](docs/migrate-cli.md#설치와-첫-실행) 후 `python3 -B examples/m31/demo.py --kubio "$KUBIO" --cli "$cli"`로 [로컬 실습](examples/m31/README.md)을 실행한다. 실패한 주문은 재전송하지 않고, 다음 주문이 대기 원점으로 가는 시점과 주 원점의 복귀를 확인한다. [M31 실측](bench/M31.md) · [장애 대응](docs/operations.md#업무-실패에-따른-제외-확인)

**인증된 주문 API를 여러 원점에 분산하기** · [설치](docs/migrate-cli.md#설치와-첫-실행) 후 `python3 -B examples/m30/demo.py --cli "$cli" --kubio "$KUBIO"`로 [로컬 실습](examples/m30/README.md)을 실행한다. 세 원점 중 한 곳을 제외하고 전부 중단한 뒤 순서대로 복구한다. [M30 수신표와 채택 범위](bench/M30.md) · [장애 대응](docs/operations.md#인증된-주문의-장애-대응)

**공개 경로와 보호된 API를 함께 옮기기** · [설치](docs/migrate-cli.md#설치와-첫-실행) 후 [로컬 실습](examples/m29/README.md)에서 `python3 -B examples/m29/demo.py --cli "$cli" --kubio "$KUBIO"`를 실행한다. 두 업무 원점이 같은 200을 보내도 인증 서버가 확인한 URI와 실제 전달 경로를 구별한다. [M29 판정과 한계](bench/M29.md) · [경로별 이식 절차](docs/migrate-cli.md#인증-경로와-재작성).

**외부 인증 이식** · [M28 실습과 CLI](docs/migrate-cli.md#외부-인증-이식)에서 쿠키를 인증 GET으로 확인하고, 승인된 POST만 사용자·그룹과 함께 업무 원점으로 보낸다. `--auth-input session`은 제한된 입력 계약을 선택한다. [비교 결과](bench/M28.md) · [장애 및 세션 철회](docs/operations.md#외부-인증-장애와-복구).

**다중 사용자 Basic 인증** · [M27 예제와 변환 명령](docs/migrate-cli.md#두-계정으로-변환과-차단-확인하기)으로 기존 bcrypt·Argon2id 계정의 이식 가능 여부를 확인한다. `python3 -B examples/m27/generate.py "$KUBIO_WORK/demo"`는 `source scripts/env.sh`로 준비한 새 디렉터리에 합성 입력을 만든다. [실제 HTTPS 검증](bench/M27.md) · [계정 교체와 롤백](docs/operations.md#basic-계정-교체와-복구).

## 설정 이식과 서비스 검증

**Caddyfile 이식** · `./scripts/kubio-migrate inspect examples/m25/Caddyfile`로 시작한다. [설치와 차단 해소](docs/migrate-cli.md) · [M26 검증](bench/M26.md). 사이트 34건은 자동으로, 인증 스트림 12건은 리스너를 지정해 통과했다. 기본은 연속 판정이다. 원점 복귀·제외 횟수가 2 이상이면 이식을 기본 차단한다. `compare`로 전환 차이를 확인하고 Caddy 2.11.9의 집계 방식을 명시적으로 선택할 수 있다. 운영 전환은 보류한다.

[M22.5 갱신 결과](bench/M22_5.md) · [Caddy 이식 판단표](docs/m22-matrix.md) · [설정 쌍](examples/m22/sites/) · [인증 스트리밍](examples/m22/streams/). 수동 TOML 일반판은 세 서비스 계약 46건을 통과했다. 고정 부하 지연을 독립 호스트에서 확인할 때까지 운영 전환은 보류한다. M22.5 커밋의 별도 복사본과 [검산 환경](bench/results/m22_5/reproduce.md)에서 `python3 -B bench/m22_5_verify.py | cmp - bench/results/m22_5/decision.json`으로 서버를 띄우지 않고 결과를 확인할 수 있다.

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

## 빌드와 성능 측정 자료

[M19 배포 빌드](docs/release.md)는 기존 일반 release를 유지하며 선택형 PGO를 추가한다. 일반 빌드에는 학습이나 LLVM 프로파일이 필요 없다. M22.5에서 선택형 PGO를 쓰려면 새 컴파일러와 잠금 파일로 다시 학습해야 한다. [측정 결과](bench/M19.md)와 [M20 산출물 해시](bench/results/m19/m20.json)에서 성능, 빌드 비용과 재현 조건을 확인할 수 있다.

[M18 전송 경로 개선](bench/M18.md)을 제품에 반영했다. 공개 설정과 한도는 유지했다. [진단·주 실험·후속 원본](bench/results/m18/)에서 동시성별 CPU, 처리량, 접속 수와 짧은 시험의 변동을 확인할 수 있다. h3는 스트림별 취소와 복구를 기능 검사로 확인했다.

[M16 리버스 프록시 통합 개선](bench/M16.md)을 제품에 반영했다. 물리 코어 2개와 1 KiB 응답을 쓴 단기 비교에서 성공당 CPU는 동시성 32·128에서 각각 6.64%·6.92% 감소했다. 32의 처리량 증가는 대조 변동보다 작았다. [검산 명령](bench/M16.md#저장본-검산)과 [남은 검증](docs/deferred-validation.md)을 참고한다. M10의 네 제품 비교는 과거 자료다.

[M15 요청당 CPU와 할당 분석](bench/M15.md)에서 연결별 IP 헤더 값 재사용을 시험했다. 동시성 32의 성공당 CPU가 네 블록 모두 증가해 현행 제품을 유지했다. [시료별 결과](bench/results/m15/samples.csv)와 [검산 명령](bench/M15.md#저장본-검산)을 함께 제공한다.

[M14 원점 요청 한도 공유 검증](bench/M14.md)과 [실행 절차](bench/README.md)에서 앞선 구조 실험의 결론을 확인할 수 있다. [M13](bench/M13.md)은 단일 포트에서의 실행 구조 비교를 다룬다. [M12](bench/M12.md)는 독립 런타임의 두 포트 대조 결과를 담았다. [M11](bench/M11.md)은 워커 CPU 고정과 프로세스 격리, [M10](bench/M10.md)은 연결 풀 실험과 4종 단기 비교, [M9](bench/M9.md)는 CPU 진단, [M8](bench/M8.md)은 첫 4종 비교와 원점 선정 근거를 담았다. [M7 지속 처리량·동시 수용량·TLS 검증](bench/M7.md)에는 측정 환경과 반복별 결과가 있다. 벤치마크 도구를 따로 검사하려면 위 가상환경에서 Go 1.24 이상으로 다음을 실행한다.

```bash
go test -race bench/load.go bench/load_test.go
python3 -B -m unittest discover -s bench -p 'test_*.py'
python3 -B bench/report.py bench/results/m7/{sustained,proxy-refine,static-refine}.json
```

## 운영 자료

- [진행 상황과 다음 검증](STATUS.md) · [개발 원문](docs/Rust_Web_Server_Codex_Prompt.md) · [설계 결정](docs/design.md)
- [설정 참조](docs/config.md) · [정적 파일](docs/files.md) · [프록시](docs/proxy.md) · [인증서](docs/tls.md)
- [호환성 표](docs/compatibility.md) · [Caddy에서 전환과 복귀](docs/migration.md) · [성능 조건과 결과](bench/README.md)
