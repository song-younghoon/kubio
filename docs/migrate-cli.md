# Caddyfile을 Kubio TOML로 이식하기

`kubio-migrate`는 Linux에서 동작하는 선택형 오프라인 도구다. 로컬 파일에서 이식할 수 있는 범위를 먼저 확인하고, 지원 범위에 있는 구성만 새 TOML 파일로 만든다. [실제로 검증한 범위](../bench/M25.md)를 확인한다. 운영 트래픽을 전환하거나 원본 서버를 중지하는 단계는 포함하지 않는다.

## 설치와 첫 실행

Python 3.11 이상, Linux의 `/proc/self/fd`와 하드 링크를 지원하는 로컬 파일 시스템이 필요하다. 검증 환경은 Linux x86_64와 Python 3.13.14다. 실행 시 Python 표준 라이브러리만 사용한다. Caddy를 설치할 필요가 없다. 변환할 때는 신뢰하는 Kubio 일반판이 필요하다.

저장소 루트에서 다음을 실행한다. `source scripts/env.sh`로 만든 디스크 작업 디렉터리에 서버와 도구를 빌드한다. 같은 경로에 설치 파일이 이미 있다면 새 디렉터리를 사용한다. 최초 Rust 빌드는 도구 체인과 Cargo 의존성이 필요하다. 두 실행 파일을 준비한 뒤에는 오프라인에서 작업할 수 있다.

```bash
set -euo pipefail
unset KUBIO_WORK
source scripts/env.sh
cargo build --locked --release
python3 -B scripts/build_migrate.py --out "$KUBIO_WORK/kubio-migrate"
cli="$KUBIO_WORK/kubio-migrate"
"$cli" inspect examples/m23/Caddyfile
"$cli" inspect examples/m23/Caddyfile --format json
"$cli" convert examples/m23/Caddyfile --out "$KUBIO_WORK/site.toml" \
    --report "$KUBIO_WORK/migration.json" --kubio "$KUBIO"
"$KUBIO" check -c "$KUBIO_WORK/site.toml"
```

`kubio-migrate` 한 파일을 실행 권한과 함께 복사할 수 있다. 소스 트리에서는 `./scripts/kubio-migrate`도 같은 동작을 한다. `--kubio`를 생략하면 PATH에서 `kubio`를 찾는다. 신뢰하는 바이너리의 절대 경로를 권장한다. 입력 파일이나 다운로드한 실행문을 검사기로 지정하지 않는다. 검사기나 일반판의 버전이 달라지면 [계약 재검증](../bench/results/m25/reproduce.md)이 필요하다.

[성공 예제](../examples/m23/Caddyfile)는 `demo.test`의 `/api/*`에서 접두사를 제거하고 예제 원점에 보낸다. `/api`와 `/apix`에서는 고정 응답을 선택한다. 파일 생성과 검사에는 원점이나 사용 가능한 포트가 필요하지 않다. [JSON 예시](../bench/results/m23/Caddyfile.json)의 첫 두 경로는 `/api/*`, `*` 순이다.

자신의 파일로 바꿀 때는 전용 디렉터리를 만들고 먼저 `inspect`를 실행한다. `@PORT@` 같은 시험 변수는 입력 문법이 아니다. 실제 주소와 포트가 채워진 파일을 사용한다. 입력 경로와 상대 자원의 기준은 아래 표를 확인한다.

```bash
"$cli" inspect ./Caddyfile --format json
destination=$(mktemp -d "$KUBIO_WORK/migration.XXXXXXXX")
"$cli" convert ./Caddyfile --out "$destination/kubio.toml" \
    --report "$destination/migration.json" --kubio "$KUBIO"
"$KUBIO" check -c "$destination/kubio.toml"
```

## 판정 읽기

| 종료 | 의미 | 다음 동작 |
|---|---|---|
| 0 | `inspect`는 분석 통과, `convert`는 검사와 게시 완료 | `validation`과 대상 파일을 확인하고 실제 요청을 대조한다. |
| 2 | 입력 오류, 미지원, 매핑 필요 또는 로컬 검증 거절 | 보고서에서 위치와 조치 방법을 찾는다. TOML은 생성되지 않는다. |
| 1 | 읽기·쓰기, 경로 충돌, 도구 실패 또는 중단 | stderr와 출력 경로를 확인하고 새 경로로 재시도한다. |
| 64 | 명령 또는 옵션 오류 | `"$cli" convert --help`로 사용법을 확인한다. |

두 명령 모두 `--format json`이면 분석 결과 한 개가 stdout으로 나온다. 사용법과 파일·검사기 오류는 stderr로 간다. `convert --report`는 출력 형식과 관계없이 같은 내용을 JSON으로 기록한다. 파일 충돌 등으로 보고서 게시도 실패할 수 있다. 최종 성공은 **종료 코드 0과 validation 값 passed**를 함께 확인한다. 게시 전 분석 결과만으로 자동 배포하지 않는다.

[스키마 kubio.migrate.v1](../scripts/migrate/schema.json)에 `file`은 파일명, `sites[].order`는 실제 첫 일치 순서, `coverage`는 구문과 토큰 집계다. `items[]`에는 다음 필드가 있다.

- `location`은 원문의 1부터 세는 행·열과 0부터 세는 문자 위치 `start`, `end`를 담는다. 끝은 제외하고 탭은 한 글자로 센다. 블록 범위에는 괄호도 들어간다.
- `site`, `path`, `feature_ids`로 사이트, 요청 범위와 [기능별 규칙](../scripts/migrate/rules.json)을 찾는다. 빈 ID 목록은 미분류다. `code`로 구체적인 원인을 구분한다. 긴 경로 조각은 숨길 수 있다.
- `decision`에는 `automatic`, `mapped`, `environment`, `shadowed` 및 차단 상태가 들어간다. `reason`은 영향, `targets`는 TOML 테이블과 키, `remedy`는 조치, `verify`는 확인할 요청이나 M22 계약 ID다. 차단된 문서의 키는 예정 위치다.
- 최상위 `status`는 `ready`, `mapping_required`, `unsupported`, `invalid` 중 하나다. 분석만 하면 `validation=not_run`이다. 실제 로컬 파일이나 설정 검사 실패는 `validation=failed`와 `validation_error`로 구분한다. 구문이 깨져 트리를 만들지 못한 경우 첫 오류부터 수정한다.

## 상태 점검 이식

[다중 원점 예제](migration.md#다중-백엔드)의 `health_uri /healthz`, `health_interval 50ms`, `health_timeout 500ms`는 같은 풀의 `health_path`, `health_interval_ms = 50`, `health_timeout_ms = 500`으로 옮긴다. 원점이 하나여도 점검 설정을 가진 풀을 만든다. 순서는 자유롭고 중복은 거절한다. 기간은 숫자와 단일 `ms`·`s`·`m`·`h` 단위로 쓴다. 정수부 1~7자리와 선택적 소수부 1~9자리 중 정수 밀리초 1~3,600,000으로 정확히 표현되는 값만 받는다. `0.5s`는 가능하고 `0.5ms`는 차단된다.

[점검 예제](../examples/m24/Caddyfile)는 실제 포트를 열지 않고 다음 명령으로 확인할 수 있다.

```bash
"$cli" inspect examples/m24/Caddyfile
"$cli" convert examples/m24/Caddyfile --out "$KUBIO_WORK/pool.toml" \
    --report "$KUBIO_WORK/pool.json" --kubio "$KUBIO"
"$KUBIO" check -c "$KUBIO_WORK/pool.toml"
```

점검 옵션은 같은 `reverse_proxy` 블록의 `health_uri`에만 적용한다. 고정 HTTP 원점과 쿼리 없는 절대 경로가 필요하다. 80번 원점은 점검 Host의 포트 표기가 달라질 수 있어 차단한다. 점검이 없던 서비스에 점검을 추가하지 않는다. 점검을 켰다면 생략한 Caddy 간격 30초와 시한 5초를 TOML에 명시한다. 직접 작성하는 Kubio TOML의 기본값은 [풀 설정](proxy.md)을 참고한다.

### P16 옵션별 적용 범위

다음 다섯 항목은 모두 기존 P16의 하위 옵션이다. 명시한 값은 같은 이름의 풀 설정으로 옮긴다. 각 옵션을 생략하면 두 서버의 기본 동작이 일치하는 범위에서 TOML 키도 생략한다.

| 옵션 | 생략 시 | 자동 이식 범위 |
|---|---|---|
| `health_passes` | 1 | 제외 후 성공 1회에 복귀 |
| `health_fails` | 1 | 점검 실패 1회에 제외. 일반 요청의 장애 판정과 별개 |
| `health_method` | `GET` | 본문 없는 `GET` 또는 `HEAD` |
| `health_status` | `2xx` | 최종 상태 코드 `200`~`599` 또는 `2xx`·`3xx`·`4xx`·`5xx`. TOML에는 문자열로 저장 |
| `health_headers` | 추가 헤더 없음 | 점검 전용 정적 헤더 블록 하나. 이름별 단일 값 |

허용하는 이름은 `X-Probe`, `X-Health-Check`, `X-Health-Probe`, `X-Health`, `X-Region`, `X-Environment`, `X-Probe-Id`, `User-Agent`다. 대소문자만 다른 이름도 중복이다. 값은 출력 가능한 ASCII 1~256자로 쓰고 양끝 공백, 쉼표, 중괄호, `$`를 넣지 않는다. 내부 공백이 있으면 따옴표로 묶는다. 자격 증명을 넣지 않는다. 보고서에는 헤더별 위치와 이름을 남기고 값을 `[redacted]`로 가린다. 생성한 TOML에는 원래 값이 들어간다.

점검 본문 매칭, 요청 본문, 별도 점검 주소, Host 변경과 리다이렉트 추적은 차단한다. `3xx`를 지정하면 첫 응답의 3xx 상태를 성공으로 세며 이동 대상에는 요청하지 않는다. 점검 시한과 별도로 연결 제한이 유지된다. Kubio는 대상별 점검 완료 후 다음 간격을 기다린다. Caddy에서는 점검이 겹칠 수 있으므로 임계값이 1이어도 [복귀 직후 재제외와 실제 요청](../bench/M25.md)을 확인한다. [M24 시한 시험](../bench/M24.md)도 참고한다.

### 변환과 차단 비교

[자동 이식 예제](../examples/m25/Caddyfile)는 두 원점에 `HEAD /ready`와 전용 헤더를 보내고 204만 성공으로 센다. [차단 예제](../examples/m25/Caddyfile.blocked)는 복귀 3회와 제외 2회를 지정한다. M25 일반판과 함께 다음 명령을 실행한다.

```bash
policy=$(mktemp -d "$KUBIO_WORK/policy.XXXXXXXX")
"$cli" inspect examples/m25/Caddyfile
"$cli" convert examples/m25/Caddyfile --out "$policy/site.toml" \
    --report "$policy/report.json" --kubio "$KUBIO"
"$KUBIO" check -c "$policy/site.toml"
status=0
"$cli" convert examples/m25/Caddyfile.blocked --out "$policy/blocked.toml" \
    --report "$policy/blocked.json" --kubio "$KUBIO" || status=$?
test "$status" = 2 && test ! -e "$policy/blocked.toml"
```

[성공 보고서](../bench/results/m25/example/report.json)에서 `items[].probe_option`은 명시한 P16 옵션을 가리킨다. P15의 경로·간격과 P16의 시한·정책은 `settings[]`에서 대상 키 `target`, 값 `value`, 출처 `source`(`explicit` 또는 `caddy_default`)를 확인한다. 기본값은 `health_uri` 위치에 모아 보여 준다. `emitted=false`는 생성한 TOML에서 생략한 키다. 구버전 검사기가 새 키를 거절하면 키를 유지하고 검사기와 실행할 서버의 버전을 맞춘 뒤 다시 변환한다.

[차단 보고서](../bench/results/m25/example/blocked.json)의 11행 23열은 `probe_passes_semantics`, 12행 22열은 `probe_fails_semantics`다. 두 임계값 중 **하나라도 2 이상이면 파일 전체의 게시를 중단**한다. 예를 들어 복귀 기준 2회에서 제외된 원점이 성공·실패·성공·성공을 돌려주면 Caddy 2.11.9에서는 세 번째부터, Kubio에서는 네 번째부터 일반 요청이 도달했다. 제외 기준 2회에서 실패·성공·실패·실패가 이어지면 세 번째와 네 번째에 각각 제외됐다.

원본의 전환 시점이 필요하다면 기존 서비스를 유지한다. 숫자를 낮추거나 옵션을 지워 통과시키지 않는다. 연속 판정을 새 정책으로 검토할 때는 별도로 작성한 [Kubio TOML 예제](../examples/m25/kubio.toml)를 `"$KUBIO" check -c examples/m25/kubio.toml`로 확인한다. 이 파일은 자동 이식 결과에 포함되지 않는다. 격리 환경에서 성공과 실패를 섞어 재생하고 [관리 소켓](operations.md)의 대상 상태와 원점이 실제 받은 일반 요청을 단계마다 대조한다.

## 차단 예제와 복구

[차단 예제](../examples/m23/Caddyfile.blocked)는 성공 예제에 원점 점검 시한 한 줄을 추가했다. 다음 명령은 종료 코드 2를 처리하고 진단 보고서만 남긴다.

```bash
status=0
"$cli" convert examples/m23/Caddyfile.blocked --out "$KUBIO_WORK/blocked.toml" \
    --report "$KUBIO_WORK/blocked.json" --kubio "$KUBIO" || status=$?
test "$status" = 2 && test ! -e "$KUBIO_WORK/blocked.toml"
```

```text
Caddyfile.blocked  unsupported  check=not_run
6:4  demo.test /api/*  P16  unsupported [probe_path_required] 같은 reverse_proxy에 유효한 health_uri가 없어 점검 대상과 시한을 연결할 수 없습니다.
```

예제의 6행 4열에 시한만 있어 어떤 경로를 검사할지 알 수 없다. 실제로 능동 점검이 필요한 경우에만 같은 `reverse_proxy` 안에 원점이 제공하는 `health_uri`를 명시하고 `inspect`와 `convert`를 다시 실행한다. 2xx 응답, 느린 점검과 일반 요청, 장애 후 복귀를 확인한다. 매핑으로 행동 차이를 무시할 수 없다. 다른 사이트의 분석은 계속되지만 한 곳이라도 차단되면 **전체 TOML 게시를 중단**한다.

## 환경 값 지정

매핑은 `inspect`와 `convert`에 동일하게 준다. 입력에 쓰인 상대 경로는 Caddyfile의 디렉터리가 기존 Caddy 작업 디렉터리였다고 가정해 절대 경로로 옮긴다. 실제 기준이 다르면 같은 파일을 가리키도록 명시적으로 매핑한다. CLI에 직접 전달하는 상대 경로는 명령 실행 디렉터리를 기준으로 한다.

| 옵션 | 적용 조건 | 확인 사항 |
|---|---|---|
| `--root /srv/site/public` | 하나의 정적 루트에만 적용. 루트 없는 파일 서비스에는 필수 | 원래 문서와 같은 내용, 읽기 권한, 404, SPA와 디렉터리 이동을 확인한다. |
| `--cert /srv/tls/chain.pem --key /srv/tls/leaf.key` | 수동 TLS의 한 쌍을 함께 지정 | 체인·SNI·만료와 키 권한을 확인한다. 키 내용은 TOML에 복사하지 않는다. |
| `--http-listen 127.0.0.1:18080` | 수동 HTTPS 전용 사이트에 추가할 IPv4 루프백 리스너 | 사용 가능한 전용 포트를 고른다. 308의 HTTPS 목적지와 빈 본문, 인증 전 원점 수신 0건을 확인한다. |

```bash
"$cli" inspect ./Caddyfile --http-listen 127.0.0.1:18080
"$cli" convert ./Caddyfile --http-listen 127.0.0.1:18080 \
    --out "$destination/tls.toml" --report "$destination/tls.json" --kubio "$KUBIO"
"$KUBIO" check -c "$destination/tls.toml"
```

기존에 없던 로컬 HTTP 리스너를 추가할 수 없는 환경에서는 변환을 중단한다. 포트 가용성, 인증서 신뢰, 원점 연결, 운영 계정의 파일 권한은 로컬 문법 검사만으로 보장할 수 없다.

## 지원 경계와 배포 전 확인

- `http://호스트:포트` 또는 `https://호스트:포트`와 단일 IPv4 `bind`를 명시한다. 여러 사이트는 스킴과 리스너가 같아야 한다. 경로는 안전한 ASCII 정확 일치나 `/prefix/*` 하위 경로를 사용한다. 지원하는 이름 있는 매처는 단일 경로·메서드·헤더·쿼리의 교집합이다. `handle`은 배타 분기, `handle_path`는 접두사를 제거한다. `route`는 작성 순서를 유지한다. 최종 기본 분기가 필요하다.
- `respond`, 로컬 307·308, 고정 재작성, `file_server`, `try_files {path} /index.html` 형태, `encode zstd gzip`, 반복 Set-Cookie·Link, 제한된 원점 헤더 교체·삭제를 지원한다. 고정 HTTP 원점, 명시한 round_robin과 상태 점검, Host를 지정한 단일 h2c 원점을 다룬다. 압축 해제 본문, 반복 헤더, 원점 요청 대상과 개수를 대조한다.
- HTTPS는 `auto_https off`, `protocols h1 h2`와 수동 인증서가 필요하다. 단일 Argon2id 계정은 realm `kubio`, 같은 사이트 전체의 동일 인증, 인증 후 `request_header -Authorization`이 필요하다. 인증 실패 응답에 상위 추가 헤더가 적용될 수 있는 조합은 차단한다. 관리 API·저장·종료 정책 차이는 [검증 기록](../bench/M23.md)에서 확인한다.
- bcrypt, 여러 계정, 정규식, CEL, 동적 원점, TLS 신뢰 변경, 미확인 플러그인, 임의 자리표시자, import, snippet, 환경 치환은 차단한다. 외부 파일이나 변수는 펼치지 않는다. 기존 인증과 신뢰 정책을 유지하고 해당 기능을 지원할 때까지 이식을 보류한다. 파일은 UTF-8 1 MiB 이하, 블록 깊이 32 이하로 제한한다. 변환 상한은 1,024개 구문, 4,096개 단어, 단어당 4,096자, 사이트 128개, 사이트당 경로 256개다.

## 파일 보호

`inspect`는 파일을 쓰지 않는다. `convert`는 필요한 로컬 참조와 실제 `kubio check`만 확인한다. 서버 실행, 관리 API 호출, 원격 파일 조회, 인증서 발급과 재로드는 수행하지 않는다. 인증 해시가 필요한 경우 생성한 TOML을 비밀 파일로 취급한다. 사이트명과 경로가 남는 보고서도 보호한다. 원문, 해시, 비밀번호 또는 개인 키를 이슈나 로그에 붙여 넣지 않는다.

입출력 경로에는 링크를 사용하지 않는다. 자신만 쓸 수 있는 별도 디렉터리에 새 경로를 지정하고 입력과 출력, 키를 정적 문서 루트 외부에 둔다. 검사와 게시 중 디렉터리와 자원을 바꾸지 않는다. 같은 디렉터리에서 0600 임시 파일을 동기화하고, 검사 후 기존 이름을 대체하지 않는 하드 링크로 최종 파일을 게시한다. 보고서와 TOML은 각각 원자적으로 게시한다. 두 파일이 하나의 트랜잭션을 구성하지는 않는다. 일반적인 인터럽트는 정리하지만 강제 종료나 전원 장애 후에는 보고서만 남거나 `.kubio-migrate-*` 임시 파일이 남을 수 있다. 실행 중인 변환이 없는지 확인한 뒤 자신이 만든 잔여 파일을 비밀 파일처럼 정리한다.
