# Caddyfile을 Kubio TOML로 이식하기

`kubio-migrate`는 Linux에서 동작하는 선택형 오프라인 도구다. 로컬 파일에서 이식할 수 있는 범위를 먼저 확인하고, 지원 범위에 있는 구성만 새 TOML 파일로 만든다. [인증 대조](../bench/M27.md)와 [점검 집계 대조](../bench/M26.md)를 확인한다. 운영 트래픽을 전환하거나 원본 서버를 중지하는 단계는 포함하지 않는다.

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

`kubio-migrate` 한 파일을 실행 권한과 함께 복사할 수 있다. 소스 트리에서는 `./scripts/kubio-migrate`도 같은 동작을 한다. `--kubio`를 생략하면 PATH에서 `kubio`를 찾는다. 신뢰하는 바이너리의 절대 경로를 권장한다. 입력 파일이나 다운로드한 실행문을 검사기로 지정하지 않는다. 검사기나 일반판의 버전이 달라지면 [계약 재검증](../bench/results/m31/reproduce.md)이 필요하다.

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
| 0 | `inspect`는 분석 통과, `compare`는 비교 완료, `convert`는 검사와 게시 완료 | `validation`과 대상 파일을 확인하고 실제 요청을 대조한다. |
| 2 | 입력 오류, 미지원, 매핑 필요, 비교할 풀 선택 오류 또는 로컬 검증 거절 | 보고서에서 위치와 조치 방법을 찾는다. TOML은 생성되지 않는다. |
| 1 | 읽기·쓰기, 경로 충돌, 도구 실패 또는 중단 | stderr와 출력 경로를 확인하고 새 경로로 재시도한다. |
| 64 | 명령 또는 옵션 오류 | `"$cli" convert --help`로 사용법을 확인한다. |

세 명령 모두 `--format json`이면 분석 결과 한 개가 stdout으로 나온다. 사용법과 파일·검사기 오류는 stderr로 간다. `convert --report`는 출력 형식과 관계없이 같은 내용을 JSON으로 기록한다. 파일 충돌 등으로 보고서 게시도 실패할 수 있다. 최종 성공은 **종료 코드 0과 validation 값 passed**를 함께 확인한다. 게시 전 분석 결과만으로 자동 배포하지 않는다.

[스키마 kubio.migrate.v1](../scripts/migrate/schema.json)에 `file`은 파일명, `sites[].order`는 실제 첫 일치 순서, `coverage`는 구문과 토큰 집계다. `items[]`에는 다음 필드가 있다.

- `location`은 원문의 1부터 세는 행·열과 0부터 세는 문자 위치 `start`, `end`를 담는다. 끝은 제외하고 탭은 한 글자로 센다. 블록 범위에는 괄호도 들어간다.
- `site`, `path`, `feature_ids`로 사이트, 요청 범위와 [기능별 규칙](../scripts/migrate/rules.json)을 찾는다. 빈 ID 목록은 미분류다. `code`로 구체적인 원인을 구분한다. 긴 경로 조각은 숨길 수 있다.
- `decision`에는 `automatic`, `mapped`, `policy`, `environment`, `shadowed` 및 차단 상태가 들어간다. `reason`은 영향, `targets`는 TOML 테이블과 키, `remedy`는 조치, `verify`는 확인할 요청이나 M22 계약 ID다. 차단된 문서의 키는 예정 위치다.
- 최상위 `status`는 `ready`, `mapping_required`, `unsupported`, `invalid` 중 하나다. 분석만 하면 `validation=not_run`이다. 실제 로컬 파일이나 설정 검사 실패는 `validation=failed`와 `validation_error`로 구분한다. 구문이 깨져 트리를 만들지 못한 경우 첫 오류부터 수정한다.

M26부터 `inspect`와 `convert` 보고서는 파일마다 `selection.mode` 한 가지로 집계한다.

| `mode` | 의미 |
|---|---|
| `blocked` | 미해결 진단이나 검사 실패로 게시할 수 없음 |
| `policy` | 점검 횟수 정책이나 외부 인증 입력 계약을 명시해 적용. 환경 매핑을 병행해도 한 번만 집계 |
| `mapping` | 환경 매핑 후 준비됨 |
| `automatic` | 매핑이나 집계 정책 변경 없이 준비됨 |

`selection.mappings`에는 지정한 매핑의 **이름**만, `selection.probe_counting`에는 선택 인자 또는 `null`을 남긴다. `selection.pools`에는 선택한 집계 정책을 적용할 풀 이름이 들어간다. `selection.limits`에서 보장되지 않는 동작을 확인한다. `probe_pools[]`에는 점검 구문을 읽을 수 있는 풀의 이름, `reverse_proxy`의 행·열, 사이트와 경로, 원점 수, 복귀·제외 임계값을 담는다.

## 인증된 다중 원점

[한 명령으로 실습하기](../examples/m30/README.md) · [시험 결과](../bench/M30.md). 수동 TLS 한 사이트에서 인증 입력이 [세션 계약](#외부-인증-이식)을 충족할 때만 `--auth-input session`을 선택한다. 먼저 [분기 순서와 재작성](#인증-경로와-재작성)의 명령으로 검사한다. 검사기에는 M31 일반판을 지정한다. 새 키를 거절하면 생성 파일을 게시하지 않는다.

`items[].branch.pool`에서 프록시 행 번호, 풀 이름, 선언 순서대로 나열된 `targets`, `balance`와 `balance_source`, 동률 처리, 능동 점검 경로·횟수 정책, `passive_health`와 `retries`를 읽는다. 같은 분기의 `auth`와 `verify`, 원본 위치, `feature_ids`, 대상 TOML 키, 점검별 `settings`를 함께 본다. 보고서도 내부 주소가 포함된 비공개 파일로 관리한다.

| 원본 | 이식 결과와 조치 |
|---|---|
| 여러 고정 HTTP 원점, 정책 생략 | Caddy 2.11.9 기본값 `random`을 기록한다. `balance_source=caddy_default`다. |
| `lb_policy round_robin`, `random`, `first`, `least_conn` | 원본 선택을 기록한다. `least_conn`은 전용 원점만 허용하고 `random_ties=true`를 쓴다. [커서와 용량의 차이](proxy.md#부하-분산과-수동-제외)를 확인한다. |
| `health_uri` | [점검 범위](#상태-점검-이식)를 적용한다. 생략한 간격과 시한은 30초·5초다. 점검 경로가 없는 풀에는 점검을 추가하지 않는다. |
| 수동 제외와 재시도 생략 | 새 보호 업무 풀에는 `passive_health=false`와 `retries=0`을 쓴다. 기존 단일 대상 축약형과 일반 경로는 종전과 같이 네이티브 수동 제외 기본값을 사용한다. |
| `fail_duration`과 업무 실패 기준 | 아래 [업무 원점별 정책](#업무-원점별-정책)을 충족하는 전용 세션 풀에서만 이식한다. |
| `unhealthy_request_count`, `lb_retries`, `lb_try_*` | 요청 수 제한과 재시도 조건을 보존할 수 없어 파일 전체를 차단한다. |

점검 임계값이 2 이상이면 두 선택이 모두 필요하다. 아래 명령에서 `pool`은 `inspect`의 점검 풀 이름, `opts`는 아래 [인증 경로 예시](#인증-경로와-재작성)의 배열이다. 횟수 차이를 확인한 뒤에만 변환을 진행한다.

```bash
"$cli" compare ./Caddyfile "${opts[@]}" --pool "$pool" --initial up --sequence FFSSFSSS
"$cli" inspect ./Caddyfile "${opts[@]}" --probe-counting caddy-2.11.9 --format json
```

- 한 풀은 서로 다른 고정 주소 1~256개, 세션 사이트의 업무 대상은 중복 사용을 포함해 총 1,024개까지다. 명시 포트가 있는 IPv4 또는 DNS 이름을 사용한다. 모호한 숫자 표기, 443, 능동 점검의 80, 동적 대상, 전송 신뢰 변경과 임의 헤더 조작은 차단한다.
- 모든 인증 주소를 각 업무 원점과 대조한다. 호스트 대소문자와 `http://` 유무를 정규화한다. 오프라인 검사는 DNS 별칭, 서로 다른 이름으로 연결되는 같은 서비스와 실제 네트워크 경로를 확인할 수 없다. 운영자가 주소와 신뢰 범위를 확인한다.
- 별도 Basic 분기는 세션과 겹치지 않는 원점에만 연결한다. 다중 대상은 두 자격 제거와 검증된 ID 전달, 명시적 순환, 능동 점검 없음 조합만 이식한다. 공개 공유 분기는 기존의 여섯 필드 제거와 단일 원점 조건을 유지한다.
- 풀 이름은 사이트와 매칭 조건, 인증 방식, 세션 위임·재작성 정보에 따라 정한다. 분기 위치만 바뀌어도 이름을 유지한다. 재로드 시 풀 설정 전체가 같아야 제외를 인계한다. Basic 계정 교체 자체는 이름을 바꾸지 않는다.

## 업무 원점별 정책

[주문 서비스 실습](../examples/m31/README.md)에서 같은 입력을 검사하고 변환한다. 아래 예의 포트는 로컬 환경에 맞춰 지정한다. 인증이 끝난 뒤 자격을 지우고 업무 URI로 재작성하는 순서는 그대로 둔다.

```bash
opts=(--auth-input session --http-listen 127.0.0.1:18080)
"$cli" inspect ./Caddyfile "${opts[@]}" --format json
"$cli" convert ./Caddyfile "${opts[@]}" --kubio "$KUBIO" --out ./orders.toml --report ./orders.json
"$KUBIO" check -c ./orders.toml
```

- 수동 TLS와 고정 HTTP 업무 원점을 쓰는 세션 분기의 `reverse_proxy` 안에서만 지정한다. 정책이 있는 업무 주소를 다른 풀과 공유하면 `shared_passive`로 차단한다. Caddy의 주소별 계수와 Kubio의 풀별 계수는 [공유·재로드 시 결과](../bench/M31.md)가 다르다. 실제로 장애를 독립 처리할 수 있는 전용 원점을 준비한 뒤 다시 검사한다.
- `fail_duration 5s`만 지정하면 전송 오류 한 번에 제외한다. 5xx 응답도 세려면 같은 블록 안에 `unhealthy_status 5xx`를 추가한다. 기간 없이 상태 등만 지정하면 `passive_window_required`로 멈춘다. 기간을 임의로 정하지 않는다. 정책을 쓰지 않을 서비스는 네 옵션을 모두 생략한다.
- 기간과 `unhealthy_latency`는 단일 단위 `ms`·`s`·`m`·`h`로 1~3,600,000ms를 정확히 표현해야 한다. `max_fails`는 1~1024이며 생략 시 1이다. `unhealthy_status`는 200~599 또는 2xx~5xx의 1~16개 항목을 허용한다. 하나의 지시어 안에서 `503 5xx`나 `503 503`은 503 한 건에 두 번 기여한다. 업무 헤더가 지연 조건도 충족하면 한 번 더 센다. 지시어 자체의 중복은 허용하지 않는다.
- `items[].branch.pool.window`에서 기간·임계값과 출처·상태·지연을 확인한다. P17의 행·열과 `settings`가 해당 TOML 키와 값을 가리킨다. 인증 거절은 업무 원점에 보내지 않고 점검은 능동 상태에만 반영한다. `compare`에서 보이는 기간 정보는 참고용이다. S/F 비교와 `--probe-counting caddy-2.11.9` 선택은 능동 점검에만 적용한다.
- 이식 후 [상태와 복구](operations.md#업무-실패에-따른-제외-확인)를 확인한다. 성공한 점검이나 주문으로 기간을 단축하지 않는다. 실패한 POST를 자동 재전송하지 않는다. 구버전 검사기가 거절하면 M31 일반판을 준비하고 새 경로에서 다시 변환한다.

## 인증 경로와 재작성

[로컬 HTTPS 실습](../examples/m29/README.md)에서는 고객·관리 원점과 세션 검증 서버를 직접 띄운다. 사용자 파일은 아래 순서로 **오프라인** 검사한다. 수동 TLS, 루프백용 HTTP 리스너와 [세션 입력 계약](#외부-인증-이식)을 먼저 확인한다. 인증 서비스가 정해진 입력 밖의 필드에 의존하면 이 옵션을 선택하지 않는다.

```bash
opts=(--http-listen 127.0.0.1:18080 --auth-input session)
"$cli" inspect ./Caddyfile "${opts[@]}"
"$cli" inspect ./Caddyfile "${opts[@]}" --format json
out=$(mktemp -d "$KUBIO_WORK/converted.XXXXXXXX")
"$cli" convert ./Caddyfile "${opts[@]}" --kubio "$KUBIO" \
  --out "$out/site.toml" --report "$out/migration.json"
"$KUBIO" check -c "$out/site.toml"
```

`items[]`의 `location`, `site`, `path`, `feature_ids`와 `targets`를 대조한다. `branch`는 배타 그룹과 실행 순위(1부터), `route` 작성 순서 또는 기본 정렬, 가린 분기 번호, 매처 행, 메서드, 헤더·쿼리 조건 유무, 인증 방식, 검증 경로, URI 변환 시점과 최종 원점 또는 상태를 연결한다. 헤더와 쿼리 값은 원본 행에서만 확인한다. `expansion`은 이름 있는 매처 수, 분기와 생성 경로 수, 원본과 확장 후 계정 수를 보여 준다. 보고서에 경로와 내부 주소가 포함되므로 보호한다.

- 바깥 `route`의 `handle`들은 작성 순서를 따른다. 일반 `handle` 그룹은 경로 하나가 있는 조건끼리만 비교한다. 끝의 별표를 제외한 긴 경로가 먼저이고 같은 경로라면 정확 매칭이 우선한다. 조건 없는 `handle`을 마지막에 둔다. 동일 정책에서 앞선 넓은 분기가 더 좁은 분기를 가리면 `covered_branch`를 확인한다. 중복, 서로 다른 인증 방식의 가림, 기본 처리 누락은 해소한 뒤 재검사한다.
- 보호 분기에는 **내부 `route`**를 둔다. 기본 정렬을 그대로 두면 작성한 위치와 달리 `rewrite`가 `forward_auth`보다 먼저 실행될 수 있다. `rewrite * /fixed`는 인증 블록 맨 앞 또는 자격 제거 후 프록시 바로 앞에서 한 번만 허용한다. `/fixed?key=value`는 전체 교체, `/fixed?`는 삭제다. 정적 쿼리의 마지막 `=`처럼 참조판이 원문을 바꾸는 형태는 차단한다.
- `handle_path /api/*`는 매칭 후 **인증 전** 접두사를 제거한다. `handle /api/*` 안에서 두 자격을 제거한 다음 `uri strip_prefix /api`를 두면 **승인 후** 제거한다. 둘을 겹치거나 `/api`까지 자동으로 보호한다고 가정하지 않는다. 매칭·인증·전달의 [실측 차이](../bench/M29.md)를 참고한다.
- 이름 있는 매처는 단일 경로와 선택적인 단일 메서드·허용된 고정 `X-` 헤더·단일 `key=value` 쿼리의 교집합만 지원한다. 예약 신원과 전달 헤더는 제외한다. 쿼리 조건에는 `strict_query=true`가 적용된다. 각 조건을 하나씩 바꿔 기본 분기를 확인한다.
- 공개 `respond` 또는 같은 업무 원점의 [자격과 신원을 모두 제거하는 공개 프록시](#외부-인증-이식)를 사용할 수 있다. 같은 사이트의 별도 Basic 분기는 내부 `route`에 `basic_auth`, 두 자격 제거와 `header_up X-Authenticated-User {http.auth.user.id}`가 있는 별도 HTTP 원점이 필요하다. 인증 방식 두 개를 한 분기에 연결하지 않는다. 주소가 달라도 실제로 같은 원점으로 해석되는지는 운영자가 확인한다.
- `session_scope`는 인증 전에 자격이 지워지거나 사이트 범위를 증명할 수 없는 경우에도 표시된다. 원래 의도와 검증 서버의 필요 입력을 확인하고 명시 순서로 다시 검사한다. `--probe-counting`은 세션 제약을 해제하지 않는다. 여러 사이트 중 한 곳이라도 미해결이면 파일 전체가 차단된다.

## 외부 인증 이식

인증 서버가 쿠키 또는 Authorization, 사이트 Host와 인증 시점의 URI·메서드만으로 승인 여부를 정하는지 먼저 확인한다. [전체 설정](config.md#외부-인증과-요청별-신원)과 [실제 비교 결과](../bench/M28.md)를 참고한다. 인증 서버가 User-Agent, 사용자 정의 헤더, 클라이언트가 제공한 신원 또는 전송 본문을 검사하면 아래 선택을 사용하지 않는다.

위 설치 명령의 `cli`와 `KUBIO`를 사용한다. 저장소 루트에서 OpenSSL과 Python으로 진행한다. 첫 명령은 예산과 기대값만 보여 준다. 둘째 명령은 루프백 서버 세 개를 띄우고 폐기용 TLS와 메모리 안의 세션으로 실제 POST를 보낸다. 종료 시 모두 정리한다.

```bash
python3 -B examples/m28/demo.py exercise --cli "$cli" --kubio "$KUBIO" --dry-run
python3 -B examples/m28/demo.py exercise --cli "$cli" --kubio "$KUBIO"
```

출력 열은 사례, 클라이언트 상태, 인증 GET 수, 업무 POST 수다. `cookie 200 1 1`, `login 302 1 0`, `gateway-off 502 0 0`, `recovered 200 1 1` 다음에 동일 입력으로 재생성한 파일 교체와 복원도 200이 된다. 실제 인증 대상 변경과 잘못된 설정 거절은 [세대 시험](../bench/M28.md#세션과-세대)에서 별도 대조했다.

### 입력과 산출물을 직접 확인하기

`prepare`는 새 비공개 디렉터리에 [템플릿](../examples/m28/Caddyfile.in)의 임시 포트, 인증서와 키를 준비한다. 업무 원점과 인증 서버는 기동하지 않는다. 생성물은 운영에 사용하지 않는다.

```bash
demo=$(mktemp -d "$KUBIO_WORK/session.XXXXXXXX")
python3 -B examples/m28/demo.py prepare "$demo/input"
http=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["HTTP"])' "$demo/input/ports.json")
input="$demo/input/Caddyfile"
listen=(--http-listen "127.0.0.1:$http")
if "$cli" inspect "$input" "${listen[@]}"; then exit 1; else test "$?" -eq 2; fi
opts=("${listen[@]}" --auth-input session)
"$cli" inspect "$input" "${opts[@]}" --format json
if "$cli" inspect "$demo/input/Caddyfile.blocked" "${opts[@]}"; then exit 1; else test "$?" -eq 2; fi
"$cli" convert "$input" "${opts[@]}" --kubio "$KUBIO" \
    --out "$demo/kubio.toml" --report "$demo/migration.json"
"$KUBIO" check -c "$demo/kubio.toml"
```

첫 차단 `session_input`은 원본 파일만으로 인증 서버 의존성을 확인할 수 없기 때문이다. `--auth-input session`은 이 입력 계약을 명시적으로 선택한다. `selection.mode=policy`, `selection.auth_input`과 `items[].forward_auth`에서 입력 필드·방향별 복사·승인 후 제거·한계를 확인한다. 두 번째 차단 `session_strip`은 Cookie 제거 누락이다. 인증 서버와 업무 원점의 자격 요구를 먼저 대조하고 원본의 명시적 `route`에서 인증 직후 두 자격을 제거한 후 새 경로로 다시 검사한다. 원본이 자격을 유지해야 한다면 이식을 중지한다.

- 단일 수동 TLS 사이트의 명시적 `route`에서 `forward_auth`, `request_header -Authorization`과 `request_header -Cookie`, 분기별 고정 HTTP 업무 원점 또는 [업무 풀](#인증된-다중-원점)을 순서대로 사용한다. 두 삭제의 순서는 서로 바꿀 수 있다. 인증 지시어 자체를 기본 정렬에 맡기거나 중첩 인증, 동적 대상, 추가 전달 옵션, 여러 번의 재작성을 쓰면 차단한다.
- 인증 대상은 명시적 포트를 가진 루프백 IPv4 HTTP 하나다. 443과 URL 쿼리는 지원하지 않는다. `uri /verify`처럼 고정 경로를 쓴다. 검증 GET에도 인증 시점의 쿼리가 전달된다. 경로·쿼리·Location에 세션 비밀을 넣지 않는다.
- `copy_headers`는 생략, 사용자 하나, 사용자와 그룹 둘을 지원한다. `Remote-User>X-Authenticated-User`처럼 이름을 바꾸거나 같은 이름을 그대로 쓴다. 한 줄에 나열하거나 블록 안에서 한 줄에 한 항목을 지정한다.
- 공개 기본 프록시를 같이 쓰는 예로 `handle /private/*` 또는 정확 경로 `handle /private` 안에 보호용 `route` 하나를 두고 다음 `handle`에서 같은 업무 원점에 연결한다. 공개 `reverse_proxy`에는 `header_up -Authorization`, `-Cookie`, `-Remote-User`, `-Remote-Groups`, `-X-Authenticated-User`, `-X-Authenticated-Groups`를 각각 별도의 `header_up` 줄로 쓴다. `/private/*`는 `/private`를 포함하지 않는다. 두 경계가 모두 보호돼야 하면 이 한 분기로 바꾸지 않는다.
- 인증 게이트웨이의 신뢰와 세션이 누락된 경우의 정책을 별도로 검사한다. 발급한 쿠키가 승인 응답에만 있으면 클라이언트로 전달되지 않는다. 인증이 시급한 서비스에서 경고를 피하려고 새 키를 제거하거나 옛 검사기로 바꾸지 않는다.

## Basic 인증과 원점 사용자 ID 이식

### 두 계정으로 변환과 차단 확인하기

위 설치 단계에서 준비한 `cli`와 `KUBIO`를 사용한다. [예제 생성기](../examples/m27/generate.py)는 로컬 `openssl`과 `caddy`로 시험용 인증서와 일회용 bcrypt 계정 두 개를 만든다. 비밀번호는 저장하지 않는다. 두 Caddyfile 중 `Caddyfile.blocked`에는 인증 후 자격 제거 지시어가 빠져 있다. 두 파일 모두 운영 환경에 사용하지 않는다.

```bash
demo=$(mktemp -d "$KUBIO_WORK/demo.XXXXXXXX")
python3 -B examples/m27/generate.py "$demo/input"
input="$demo/input/Caddyfile"
listener=(--http-listen 127.0.0.1:18081)
"$cli" inspect "$input" "${listener[@]}" --format json
"$cli" convert "$input" "${listener[@]}" --out "$demo/kubio.toml" \
    --report "$demo/report.json" --kubio "$KUBIO"
"$KUBIO" check -c "$demo/kubio.toml"
status=0
"$cli" inspect "$input.blocked" "${listener[@]}" || status=$?
test "$status" = 2
```

차단본에서 `authorization_scope`가 나타나면 기존 원점이 자격 헤더를 요구하는지 먼저 확인한다. 요구한다면 원본 서비스를 유지한다. 자격을 전달하지 않는 정책을 확인한 경우에만 원본의 인증 직후에 `request_header -Authorization`을 두고 Caddy에서도 동작을 대조한다. 같은 환경 매핑으로 다시 검사하고 새 출력 경로에 변환한다. `--probe-counting`으로 인증 차단을 해제할 수 없다. 설정 교체 때도 같은 과정을 거친다. 구판 서버가 신규 계정 목록을 거부하면 `check_rejected`로 게시를 중단한다.

실서비스에서는 위 `input`을 실제 Caddyfile 경로로, `--http-listen`을 추가할 수 있는 루프백 주소로 바꾼다. 원본의 수동 인증서 경로가 바뀌면 `--cert`와 `--key`도 함께 지정한다. 사용자 이름이나 비밀번호는 명령 인자로 넣지 않는다. 보호된 파일에서 계정과 해시를 읽고 변환한 TOML만 같은 원문을 보관한다. 이 파일과 원본은 정적 파일 루트 밖에서 접근을 제한한다.

### 보고서 읽기

- `items[]`에서 `basic_auth`의 A01 또는 A02, 각 계정의 `account_index`(1부터), `request_header`의 H01과 `header_up`의 H02를 행·열로 대조한다. 중복 사용자명·잘못된 해시는 해당 계정 위치를 가리키며 파일 전체가 차단된다.
- 보호된 `reverse_proxy` 행의 `auth`에서 `algorithm`, `account_count`, `algorithm_source`와 `realm_source`를 확인한다. `explicit`은 원본 명시, `caddy_default`는 생략으로 인한 기본값이다. [2.11.9 어댑터](https://github.com/caddyserver/caddy/blob/v2.11.9/modules/caddyhttp/caddyauth/caddyfile.go#L45-L68)는 알고리즘 생략 시 bcrypt를 선택한다. realm을 생략하면 [인증 모듈](https://github.com/caddyserver/caddy/blob/v2.11.9/modules/caddyhttp/caddyauth/basicauth.go#L42-L43)의 `restricted`를 TOML에 명시한다. 기존 Kubio 단일 Argon2id 설정의 기본 realm은 `kubio`다.
- 같은 행에서 `authorization_removed`는 자격 제거, `user_header`는 인증된 사용자 ID 전달을 뜻한다. 사용자명·해시·사용자 지정 realm의 원문을 보고서에 쓰지 않는다. 형식 검사가 성공해도 비밀번호가 일치하는지는 확인할 수 없다.

### 보호 범위와 계정 조건

한 사이트에 한 `basic_auth` 블록을 둔다. [Caddy 문법](https://caddyserver.com/docs/caddyfile/directives/basic_auth)에 따라 블록의 각 줄에 고정 사용자명과 해당 알고리즘의 해시를 한 개씩 둔다. 사용자명을 소문자로 바꾸거나 해시를 다시 생성하지 않는다. 인증 없는 사이트와 섞는 경우도 공개 프록시가 아래 두 헤더를 모두 명시적으로 지워야 한다.

| 항목 | CLI가 허용하는 범위 |
|---|---|
| 계정 | 블록당 1~256개. 경로별로 복제한 뒤 전체 4,096개 이내. 사용자명은 대소문자를 구별하는 ASCII 영숫자와 `_.@+-`로 된 1~128자 |
| realm | 같은 문자에 내부 공백도 허용. 공백이 있으면 인용하고 앞뒤 공백은 제외 |
| bcrypt | 원래 60자 형식을 유지. 2a·2b·2y와 비용 04~14, 정규 base64 성분 검사 |
| Argon2id | PHC v19, `m=8192..65536`, `t=1..10`, `p=1..8`. 단일 계정·realm `kubio`·사이트 전체 보호·ID 미전달은 기존 TOML 형태 유지 |
| 자격과 ID | 인증 직후 `request_header -Authorization`을 명시. 보호된 프록시에서만 `header_up X-Authenticated-User {http.auth.user.id}` 한 개로 검증된 ID 전달. 부분 치환이나 다른 필드와의 결합은 차단 |

**bcrypt는 72바이트 경계를 확인한다.** [실제 HTTPS 대조](../bench/M27.md)에서 Caddy 2.11.9가 처음 72바이트가 같은 더 긴 입력을 허용한 경우에도 Kubio는 72바이트를 초과하면 거절한다. 문자 수와 바이트 수는 다를 수 있다. 기존 해시만으로 원래 길이를 판단할 수 없으므로 실제 사용자가 전환 전에 확인한다. [RFC 7617](https://www.rfc-editor.org/rfc/rfc7617.html#section-2)의 사용자명 구분자와 제어 문자 제한도 확인한다.

### 공개 분기와 보호 분기가 같은 원점으로 갈 때

[예제](../examples/m27/Caddyfile.in)의 전체 보호 구성을 분리한다면 다음 형태를 쓴다. 아래는 범위를 설명하는 조각이다. 꺾쇠 부분은 기존 계정 목록을 가리킨다.

```text
route {
    handle /private/* {
        basic_auth bcrypt team {
            <사용자명> <기존-해시>
        }
        request_header -Authorization
        reverse_proxy 127.0.0.1:9101 {
            header_up X-Authenticated-User {http.auth.user.id}
        }
    }
    handle {
        reverse_proxy 127.0.0.1:9101 {
            header_up -Authorization
            header_up -X-Authenticated-User
        }
    }
}
```

고정 경로 하나와 기본 경로 하나를 각각 배타적인 `handle`로 두며 각 분기는 고정 프록시 한 곳으로 끝난다. `/private/*`는 `/private/`와 `/PRIVATE/item`에 일치한다. `/private`와 `/privatex`는 공개 분기로 간다. 이 구분이 의도와 다르면 전환을 중단한다. 혼합 사이트에서 비ASCII 경로와 재작성, 복잡한 매처, 정적 파일이나 상위 인증 중첩은 지원 범위에 넣지 않는다.

Kubio는 클라이언트가 보낸 `X-Authenticated-User`를 제거한다. 하이픈을 밑줄로 해석하는 원점도 있으므로 `X_Authenticated_User`처럼 일부 또는 모든 하이픈을 밑줄로 바꾼 이름도 제거한다. 이식 도구에서는 이 별칭을 매처와 헤더 편집에 사용할 수 없다. 원본에서도 이 값을 받지 않으려면 ID를 전달하지 않는 원점에 `header_up -X-Authenticated-User`를 명시한다. 원점이 다른 경로나 직접 접속을 허용한다면 이 헤더만으로 사용자를 신뢰할 수 없다. 원점 접근을 제한하고 각 계정의 허용·거절과 원점의 실제 수신을 함께 대조한다. 계정 교체·롤백 시에는 [운영 안내](operations.md)에 따라 기존 연결과 진행 중인 스트림도 별도로 확인한다.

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
| `health_passes` | 1 | 제외 후 성공 1회에 복귀. 2~65,535회는 집계 정책 선택 필요 |
| `health_fails` | 1 | 점검 실패 1회에 제외. 2~65,535회는 집계 정책 선택 필요 |
| `health_method` | `GET` | 본문 없는 `GET` 또는 `HEAD` |
| `health_status` | `2xx` | 최종 상태 코드 `200`~`599` 또는 `2xx`·`3xx`·`4xx`·`5xx`. TOML에는 문자열로 저장 |
| `health_headers` | 추가 헤더 없음 | 점검 전용 정적 헤더 블록 하나. 이름별 단일 값 |

허용하는 이름은 `X-Probe`, `X-Health-Check`, `X-Health-Probe`, `X-Health`, `X-Region`, `X-Environment`, `X-Probe-Id`, `User-Agent`다. 대소문자만 다른 이름도 중복이다. 값은 출력 가능한 ASCII 1~256자로 쓰고 양끝 공백, 쉼표, 중괄호, `$`를 넣지 않는다. 내부 공백이 있으면 따옴표로 묶는다. 자격 증명을 넣지 않는다. 보고서에는 헤더별 위치와 이름을 남기고 값을 `[redacted]`로 가린다. 생성한 TOML에는 원래 값이 들어간다.

점검 본문 매칭, 요청 본문, 별도 점검 주소, Host 변경과 리다이렉트 추적은 차단한다. `3xx`를 지정하면 첫 응답의 3xx 상태를 성공으로 세며 이동 대상에는 요청하지 않는다. 점검 시한과 별도로 연결 제한이 유지된다. Kubio는 대상별 점검 완료 후 다음 간격을 기다린다. Caddy에서는 점검이 겹칠 수 있으므로 임계값이 1이어도 [복귀 직후 재제외와 실제 요청](../bench/M25.md)을 확인한다. [M24 시한 시험](../bench/M24.md)도 참고한다.

### 원점이 언제 다시 요청을 받을 수 있는지 비교하기

[자동 이식 예제](../examples/m25/Caddyfile)는 두 원점에 `HEAD /ready`와 전용 헤더를 보내고 204만 성공으로 센다. 여기서는 [M25의 차단 예제](../examples/m25/Caddyfile.blocked)를 그대로 사용한다. 이 파일은 실패 2회에 제외, 성공 3회에 복귀를 요청한다. 두 임계값 중 하나라도 2 이상이면 기본 검사에서 게시가 차단된다. 첫 명령의 예상 종료 코드는 2다.

```bash
input=examples/m25/Caddyfile.blocked
status=0
"$cli" inspect "$input" --format json || status=$?
test "$status" = 2
"$cli" compare "$input" --pool pool_1 --initial up --sequence FFSSFSSS
"$cli" compare "$input" --pool pool_1 --initial up --sequence FFSSFSSS --format json
```

11행 23열에 `probe_passes_semantics`, 12행 22열에 `probe_fails_semantics`가 표시된다. `compare`는 이 두 진단이 있어도 실행된다. `inspect`에 표시된 점검 풀이 하나면 `--pool`을 생략해도 된다. 여러 풀이면 새로 분석한 파일의 `probe_pools[].pool`에서 하나를 고른다. 이름은 입력을 수정한 뒤 달라질 수 있다.

`--initial up`은 가용, `--initial down`은 제외에서 시작한다. 시작 시 진행 횟수는 0이다. `--sequence`에는 **한 대상의 점검이 끝난 순서대로** 성공 `S`와 실패 `F`를 1~1,024자 붙여 쓴다. 취소된 점검은 뺀다. `K`는 Kubio 기본 연속 판정, `X`는 Caddy 2.11.9에서 확인한 상태 전환 사이 누적 판정이다.

| 완료 순번 | 결과 | K 상태·진행 | X 상태·진행 |
|---:|---|---|---|
| 1 | F | 가용 1 | 가용 1 |
| 2 | F | 제외 0 | 제외 0 |
| 3 | S | 제외 1 | 제외 1 |
| 4 | S | 제외 2 | 제외 2 |
| 5 | F | 제외 0 | 제외 2 |
| 6 | S | 제외 1 | 가용 0 |
| 7 | S | 제외 2 | 가용 0 |
| 8 | S | 가용 0 | 가용 0 |

가용일 때는 제외까지 쌓인 실패 수를, 제외일 때는 복귀까지 쌓인 성공 수를 표시한다. 5번째 점검이 실패해 연속 성공이 끊어진다. X는 앞선 성공 두 건을 유지해 6번째 직후부터 요청을 받을 수 있고, K는 8번째 직후부터 받을 수 있다. 단일 원점이 제외되면 이 풀은 503을 반환한다. 다른 정상 원점이 있으면 대신 처리할 수 있다. 실제로 몇 번째 사용자 요청을 받는지와 복구 시각은 점검 결과열만으로 알 수 없다.

[비교 스키마 kubio.probe-compare.v1](../scripts/migrate/compare.schema.json)에서 `steps[].K`와 `steps[].X`의 `up`은 각 단계 직후의 가용 여부다. `progress`는 다음 전환을 위한 진행 횟수다. 위 결과에서 진행 횟수가 처음 다른 `first_progress_difference`는 5, 가용 여부가 처음 다른 `first_difference`는 6이다. `intervals`의 `[[6,7]]`은 양끝을 포함한다. 차이가 없다면 해당 최초 순번은 `null`이고 가용성이 같으면 구간은 `[]`다. 비교 성공은 파일 게시 허가를 뜻하지 않는다.

### 횟수 집계만 명시적으로 선택해 변환하기

실행 중인 Caddy 버전은 자동 추정하지 않는다. 기존 서비스가 2.11.9의 전환 사이 누적을 사용하고 아래 차이를 수용할 수 있는 경우에만 같은 옵션으로 다시 분석하고 변환한다.

```bash
out=$(mktemp -d "$KUBIO_WORK/policy.XXXXXXXX")
"$cli" inspect "$input" --probe-counting caddy-2.11.9 --format json
"$cli" convert "$input" --probe-counting caddy-2.11.9 \
    --kubio "$KUBIO" --out "$out/site.toml" --report "$out/migration.json"
"$KUBIO" check -c "$out/site.toml"
```

`--probe-counting caddy-2.11.9`는 임계값이 하나라도 2 이상인 **모든 지원 풀**에 `health_counting = "caddy_2_11_9"`를 쓴다. 원본의 2와 3, 두 원점, HEAD, 204, 전용 헤더, 250ms 간격과 800ms 시한은 유지한다. 점검이 없거나 두 임계값이 생략 또는 1인 풀에는 새 키를 추가하지 않는다. 기존의 다른 차단 사유는 그대로 남는다.

보고서의 `items[].probe_option`은 명시한 P16 옵션이다. `settings[]`에서 대상 키 `target`과 값 `value`, 출처 `source`를 확인한다. `explicit`은 원본에 쓴 값, `caddy_default`는 Caddy의 기본값, `policy`는 사용자가 고른 집계 정책이다. 기본값과 선택 정책은 `health_uri` 위치에서 확인한다. `emitted=false`인 기본 키는 TOML에 쓰지 않는다. 구버전 검사기가 새 키를 거절하면 최종 TOML은 생성되지 않는다. 실제로 실행할 M31 일반판을 검사기로 지정해 새 출력 경로로 재시도한다.

**같은 완료 순서에서의 횟수 집계만 지원한다.** Kubio는 대상별로 점검을 마친 뒤 간격을 기다린다. Caddy에서는 점검이 겹쳐 완료 순서와 재제외 시점이 달라질 수 있다. 기존 즉시 제외(`passive_health=true`)에서만 일반 요청 장애가 진행 횟수를 무효화한다. 재로드 시 동일한 평문 풀의 제외만 인계하며 진행은 새로 시작한다. 격리 환경에서 [관리 소켓](operations.md)의 상태와 원점 수신을 [실제 전환 검증](../bench/M26.md)처럼 대조한다. 연속 판정을 원할 경우 [별도 TOML 예제](../examples/m25/kubio.toml)로 새 정책을 검토한다. 임계값을 낮춰 자동 이식을 통과시키지 않는다.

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
- HTTPS는 `auto_https off`, `protocols h1 h2`와 수동 인증서가 필요하다. [Basic 인증](#basic-인증과-원점-사용자-id-이식) 뒤에는 `request_header -Authorization`이 필요하다. 인증 실패 응답에 상위 추가 헤더가 적용될 수 있는 조합은 차단한다. 관리 API·저장·종료 정책 차이는 [검증 기록](../bench/M23.md)에서 확인한다.
- 위 범위를 벗어난 외부 인증, 동적 계정 저장소, 정규식, CEL, 동적 원점, TLS 신뢰 변경, 미확인 플러그인, 임의 자리표시자, import, snippet, 환경 치환은 차단한다. 외부 파일이나 변수는 펼치지 않는다. 기존 인증과 신뢰 정책을 유지하고 해당 기능을 지원할 때까지 이식을 보류한다. 파일은 UTF-8 1 MiB 이하, 블록 깊이 32 이하로 제한한다. 변환 상한은 1,024개 구문, 4,096개 단어, 단어당 4,096자, 사이트 128개, 사이트당 경로 256개다.

## 파일 보호

`inspect`와 `compare`는 파일을 쓰지 않는다. `convert`는 필요한 로컬 참조와 실제 `kubio check`만 확인한다. 서버 실행, 관리 API 호출, 원격 파일 조회, 인증서 발급과 재로드는 수행하지 않는다. 인증 해시가 필요한 경우 생성한 TOML을 비밀 파일로 취급한다. 사이트명과 경로가 남는 보고서도 보호한다. 원문, 해시, 비밀번호 또는 개인 키를 이슈나 로그에 붙여 넣지 않는다.

입출력 경로에는 링크를 사용하지 않는다. 자신만 쓸 수 있는 별도 디렉터리에 새 경로를 지정하고 입력과 출력, 키를 정적 문서 루트 외부에 둔다. 검사와 게시 중 디렉터리와 자원을 바꾸지 않는다. 같은 디렉터리에서 0600 임시 파일을 동기화하고, 검사 후 기존 이름을 대체하지 않는 하드 링크로 최종 파일을 게시한다. 보고서와 TOML은 각각 원자적으로 게시한다. 두 파일이 하나의 트랜잭션을 구성하지는 않는다. 일반적인 인터럽트는 정리하지만 강제 종료나 전원 장애 후에는 보고서만 남거나 `.kubio-migrate-*` 임시 파일이 남을 수 있다. 실행 중인 변환이 없는지 확인한 뒤 자신이 만든 잔여 파일을 비밀 파일처럼 정리한다.
