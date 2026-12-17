# Kubio 장애 대응과 설정 복구

## 전단 뒤의 주문 거절 확인

현행 K에는 고객 IP별 한도가 없다. 먼저 전단의 수신 주소, 허용한 직접 경로, 전단의 거절 기록과 Kubio·인증기·업무 원점의 수신 횟수를 대조한다. 주문 응답이 끊기면 처리 결과부터 확인한다. [후보 N의 403·429·503 구분과 신뢰 목록 원복](m37-client.md#장애-판별)은 [M37 실습](../examples/m37/README.md)에서만 사용한다. 후보의 지표나 설정을 현행 K에서 기대할 수 없다.

## 상주 메모리 확인

먼저 서비스가 직접 쓰는 메모리와 함께 쓰는 파일 페이지를 구분한다. 아래는 Linux에서 직접 관리하는 프로세스의 PID와 설정 파일을 지정해 확인하는 예다. 관리 조회도 메모리를 쓸 수 있으므로 한 단계마다 먼저 메모리를 읽는다.

```bash
: "${pid:?Kubio PID}" "${cfg:?실행 중인 설정 경로}"
grep -E '^(Rss|Pss|Pss_Anon|Pss_File|Pss_Shmem|Private_Clean|Private_Dirty):' "/proc/$pid/smaps_rollup"
grep '^Threads:' "/proc/$pid/status"
find "/proc/$pid/fd" -mindepth 1 -maxdepth 1 | wc -l
kubio status -c "$cfg"
```

기동, 같은 요청 예열, 동시 요청 유지, 요청 종료, 원점 유휴 시한 경과 후에 각각 기록한다. PID와 시작 시각, 설정 세대, 활성 요청·SSE·허가·대기·은퇴 세대 및 실제 원점 연결 수를 함께 확인한다. 프로세스가 바뀌면 새 계열로 분리한다. PSS에 private 수치나 cgroup 수치를 더하지 않는다. 같은 바이너리의 다른 인스턴스가 시작되거나 끝나면 파일 페이지 분담량도 달라진다.

| 현행 K의 루프백 사례 | PSS 관측량 | 해석 |
|---|---:|---|
| 최소 고정 응답 17회 | 6,897~7,049 KiB | 상태 조회 전 새 프로세스 두 번 |
| HTTP 풀 1 / 16 / 64개 모두 사용 | 6,925 / 7,510 / 9,409 KiB | 풀별 유휴 소켓 하나와 클라이언트 하나, 네 표본의 중앙값 |
| 연결 32 / 128개에 응답 보류 | 8,928 / 12,941 KiB | 각각 새 프로세스 한 번. 같은 연결 수의 유휴 상태보다 익명 PSS가 860 / 3,132 KiB 더 컸다. |
| 인증된 HTTPS 주문과 H2 SSE | 예열 9,813 → 원복 후 10,267 KiB | 원점과 인증기 유휴 연결이 세 개 남았다. 종료 시 닫혔다. |
| 짧은 유휴 시한으로 24회 재로드 | 예열 7,133 → 마지막 7,405 KiB | 양쪽 모두 FD 12개, 태스크 3개, 원점 연결 0개 |

각 행은 별도 시험이다. 위 수치를 합산하거나 컨테이너의 하드 한도로 사용하면 짧은 최고치, 파일 캐시와 커널 소켓 비용을 놓칠 수 있다. 트래픽, 원점별 연결 수와 신뢰 정책에 맞게 자체 표본을 확보한다. 같은 풀을 공유하면 장애 판정과 허가도 공유하므로 인증·업무·실패 격리가 필요한 원점은 분리한다. 스트림 종료와 원점 소켓 회수를 확인했는데도 같은 조건에서 익명 PSS가 계속 오르면 해당 시점과 설정 세대를 보존한다.

[M36 상세 표](../bench/M36.md) · [정지점 CSV](../bench/results/m36/checkpoints.csv) · [새 측정 절차](../bench/results/m36/reproduce.md). HTTP 전용 풀의 TLS 초기화를 뺀 후보는 고정 부하 지연 경보로 보류했다. 현행판 용량 계산에는 후보 수치를 쓰지 않는다.

## 인증된 주문 서비스에서 장애와 원복 확인

[한 명령 실습](../examples/m35/README.md)에서 실제 사용할 절차를 합성 주문으로 연습한다. [M35 구간별 결과](../bench/M35.md)와 [서비스별 도입 조건](../bench/M35-features.md)을 먼저 확인한다.

1. 변경 전 정상 TOML과 참조 파일을 별도로 보관한다. `kubio status -c site.toml`에서 설정 세대와 원점별 가용 상태를 기록한다. 경로별 정상 응답, 인증 거절, 사용자·그룹과 주문 ID별 원점 수신을 대조한다.
2. 상태 점검은 성공해도 주문이 실패할 수 있다. 인증기 장애 시 업무 원점에 요청이 갔는지 먼저 확인한다. 업무 503은 사용자 실패로 세고, 같은 원점에서 두 번째 오류가 난 시점과 대기 원점의 첫 성공을 따로 본다. 응답을 못 받은 POST는 주문 ID로 처리 여부를 조회한다. 처리 결과를 모르는 상태에서 재전송하지 않는다.
3. 인증서 교체는 `kubio cert reload -c site.toml` 후 별도 새 TLS 연결로 리프와 이름을 확인한다. 교체 전 스트림과 두 번째 이름도 확인한다. 업무 실패 두 건의 만료가 다르면 첫 건이 만료될 때 원점이 재편입될 수 있다. 남은 실패 수와 실제 재편입 후의 지연을 함께 본다.
4. 같은 경로에 다음 설정을 준비하고 `kubio check -c site.toml` 후 `kubio reload -c site.toml`을 실행한다. 거절되면 현재 세대를 확인한다. 원복하려면 보관한 문서와 필요한 참조 파일을 복원하고 다시 검사·재로드한다. 성공한 원복은 새 세대다. 같은 연결의 다음 요청과 새 연결에서 모두 이전 동작을 확인하고, 진행 중이던 SSE의 마지막 데이터와 종료도 확인한다.
5. 부하 해제 후 활성 요청·허가·대기·은퇴 세대, 유휴 연결과 FD를 예열 이후와 대조한다. 프로세스 종료는 승인된 실습 환경에서만 확인한다. 짧은 PSS 증가만으로 누수를 판정할 수 없다.

운영 전환 전에는 [분리 호스트 절차](m35-hosts.md)로 발생기 실행 대기와 출발 후 지연, 동시성 128의 처리량을 다시 검증한다.

## 지나간 인증서 경보 확인

현재 정상인데 밤에 경보가 왔다면 실행 중인 Kubio의 소유자 계정으로 조회한다. 디스크의 설정을 편집했거나 이름을 삭제했어도 당시 번호와 이름을 그대로 볼 수 있다.

```bash
cfg=site.toml
kubio cert events -c "$cfg" --limit 256
kubio cert events -c "$cfg" --host alpha.test --limit 20
kubio cert status -c "$cfg" --only-problems --check
```

1. 첫 줄의 실행 식별자와 보관 범위를 확인한다. 실행이 바뀌었거나 덮어쓴 기간에 속하는 장애는 이력만으로 복원할 수 없다. 같은 이름이라도 `id`가 다르면 별도 관측이다.
2. 같은 실행·이름·식별자의 행을 순번으로 읽는다. `why`는 당시 위험 사유, `prior`는 전환 직전 사유다. `critical` 중에도 `available=true`일 수 있다. `unavailable`이 있었는지, 해제가 `manual_reload`나 `automatic_publish`였는지, `policy_change`였는지 구분한다. `unmonitored`는 삭제·TLS 해제다. 수동 교체 실패 후 원래 파일을 다시 읽어도 확인된 실패가 사라질 수 있으므로 버전과 지문을 대조한다.
3. `previous_ms`는 같은 관측에서 양 끝이 남은 직전 위험 등급의 단조 시계 간격이다. [현재 위험](#인증서-경보를-받았을-때)을 별도로 보고, 새 전체 연결에서 루트·이름·지문을 확인한다. 과거에 모든 클라이언트가 성공했는지는 알 수 없다.
4. `kubio_certificate_event_drops_total`은 작업 로그도 포함한다. 이 값과 `overwritten`을 별도로 추적한다. 짧은 사건이 다음 수집 전에 끝나는 경우에는 [선택형 수집기와 공백 경보](../examples/m34/monitor/README.md)를 붙일 수 있다.

### 자동 조회와 공백 처리

`-c`는 소켓 위치만 선택한다. 호스트 필터는 설정에 적은 이름과 정확히 일치시킨다. ASCII 대소문자와 마지막 점은 무시한다. 와일드카드 사이트는 따옴표로 감싼 `'*.example.test'`처럼 조회한다. 기본 최근 20건, 최대 256건이다. 공개 경로에 보고서를 쓰지 않는다.

```bash
umask 077
# 최초 보관본을 확인하고 지금부터 추적할 기준점을 얻는다.
kubio cert events -c "$cfg" --json --limit 256 >initial.json
cursor=$(python3 -c 'import json; print(json.load(open("initial.json"))["next_cursor"])')
rc=0
kubio cert events -c "$cfg" --json --after "$cursor" --limit 20 >page.json || rc=$?
printf 'exit=%s\n' "$rc"
```

예시는 비어 있는 소유자 전용 폴더에서 실행한다. `cfg`에는 실제 설정의 절대 경로를 지정한다. 파일을 계속 덮어쓰지 말고 실제 수집에는 [게시 실패와 재시작을 처리하는 소비기](../examples/m34/monitor/collect.py)를 사용한다.

| 종료 | JSON과 운영자 조치 |
|---|---|
| 0 | `gap=initial`이면 첫 조회다. `missing=null`, 이전 기간의 연속성은 모른다. `gap=none`이면 해당 커서 뒤에서 전역 손실이 없고 `missing=0`이다. |
| 4 | 유효한 결과와 공백 경고가 함께 온다. `overwritten`이면 커서 이후 없어진 전역 건수, `restart`이면 실행 변경과 `missing=null`이다. 공백 자체를 기록하고 남은 사건을 처리한 뒤 진행한다. |
| 3 | 소켓 실패·기동 중·구형 서버·형식이나 크기 오류·불완전한 응답. 출력 실패도 포함한다. 결과를 폐기하고 마지막 저장 커서로 재시도한다. |
| 64 | 중복·잘못된 인자 또는 같은 실행의 미래 순번이다. 서비스와 기준점을 확인한다. |

JSON v1에서 빈 이력은 `oldest=null, latest=0`이다. `latest>0`인데 `events=[]`라면 검사한 보관 구간에 일치하는 사건이 없었다. 먼저 `gap`을 본다. 첫 호출은 최근 일치 행을 오름차순으로 보여주고 `next_cursor`를 현재 끝에 둔다. 앞에 남은 일치 행은 `older_available=true`로 표시한다. `--limit 256`으로 전체를 확인할 수 있다. 수집 시작점을 새로 잡을 때도 `--after` 없이 호출하고 이전 공백과 기준 변경 시각을 별도 기록한다.

`--after`에는 같은 필터로 마지막에 저장한 `run_id:seq`를 쓴다. 해당 순번 뒤부터 오름차순으로 읽는다. `has_more=true`면 페이지 처리를 마친 뒤 `next_cursor`로 이어 읽는다. 이 커서는 다음 미반환 일치 행 직전까지 검사한 전역 위치다. 일치가 없어도 전진한다. 매번 새 스냅샷을 읽으므로 페이지 사이에 덮어쓰기가 일어날 수 있다. 보관 구간이 101~356이면 100 뒤는 연속이고, 98 뒤는 99·100 두 건의 공백이다. 이 중 특정 이름의 건수는 알 수 없다. 응답 검증이나 처리 결과 저장 실패 시 커서를 전진시키지 않는다.

## 인증서 경보를 받았을 때

1. 서비스 소유자 계정으로 실행 중인 설정 경로를 지정한다. 첫 행의 이름·세대와 실제 장애 사이트를 대조한다. `first_site`는 현재 설정의 0부터 시작하는 번호다. 문제가 없으면 `null`이다. 로그나 호스트가 포함된 관리 응답은 비공개로 보관한다.

```bash
cfg=site.toml
rc=0
kubio cert status -c "$cfg" --only-problems --check || rc=$?
printf 'cert status exit=%s\n' "$rc"
kubio cert status -c "$cfg" --json
kubio metrics -c "$cfg" | grep '^kubio_certificate_'
```

| 종료 | 셸에서의 해석 |
|---|---|
| 0 | `--check`에서는 감시 대상이 모두 정상이다. `monitored=0`이면 TLS 대상이 없다. 옵션 생략 시 조회 자체가 성공했다는 뜻이다. |
| 1 | 주의 또는 최초 발급 준비. 유예 중 준비만 있는지 `risk`를 본다. |
| 2 | 긴급 또는 제공 불가. 잔여 시간과 새 연결부터 확인한다. |
| 3 | 제어 소켓 오류·시간 초과, 준비 전·종료 중, 구형 응답·잘린 응답·4 MiB 초과 등으로 확인할 수 없다. 서비스와 소켓 권한을 확인한다. |
| 64 | 인자 오류. `kubio --help`를 확인한다. |

2. `--only-problems`는 불가 → 긴급 → 주의 → 준비 순으로 표시한다. 같은 등급에서는 만료 정보가 없는 대상을 먼저, 이후 만료가 빠른 대상부터 보여 준다. 전체 수 `total`, 대상 수 `monitored`, 준비 포함 문제 수 `problems`는 필터와 무관하다. `--json`의 `certificates` 배열에서 `risk_reasons`, `action`, `consecutive_failures`, `failure_stage`를 확인한다.
3. `expiring`·`imminent`가 수동 인증서에 뜨면 교체 쌍과 되돌릴 쌍을 준비한다. `replacement_failed`면 일괄 교체에서 거절된 모든 쌍을 고친다. 자동 관리의 `first_issue`만 있으면 기다린다. `issuance_overdue`·`renewal_delayed`·`retry_overdue`는 허가 대기, CA와 저장소를 확인한다. `retry_at_or_after_expiry`면 다음 시도 전에 서비스가 끊길 수 있다. 아래 원인별 조치를 즉시 시작한다. `not_yet_valid`이면 운영 시각과 발급 시각을 대조한다. `expired`면 같은 프로세스의 다른 이름도 따로 확인한다. 경보 기능은 주문·백오프·라우팅·재로드를 조작하지 않는다.
4. 수동 파일을 복구한 경우에만 `kubio check -c "$cfg"` 후 `kubio cert reload -c "$cfg"`를 실행한다. 자동 관리라면 작업 원인을 고친 뒤 다음 시도와 게시를 확인한다. 연속 실패가 0이고 다음 갱신이 예약됐는지 확인한다. 경보 해제 뒤 새 프로세스로 전체 핸드셰이크를 수행해 신뢰 루트·SNI·호스트와 실제 지문을 대조한다. 예를 들어 실습 이름과 포트, 신뢰 파일을 실제 값으로 채운다.

```bash
set -o pipefail
openssl s_client -connect "127.0.0.1:$port" -servername "$host" \
  -verify_hostname "$host" -verify_return_error -CAfile "$root" -no_ticket </dev/null |
  openssl x509 -noout -dates -fingerprint -sha256
kubio cert status -c "$cfg" --json --check
```

### 지표와 누락 판단

`kubio_certificate_` 뒤에 붙는 `risk`·`not_after_seconds`·`retry_at_seconds`·`retry_margin_seconds`는 숫자 `site`와 제한된 `source`를 쓴다. TLS 비활성은 제외하고 값이 없으면 해당 시계열을 생략한다. 여유 0은 실제 표본이다. 등급은 [판정표](tls.md#경보-판정)에 따른다. `identity`는 프로세스 내 관측을 구분하는 불투명한 숫자 값이다. [수집기](../examples/m33/monitor/README.md)는 이를 이용해 같은 번호에 새 사이트가 들어왔을 때 라벨을 교체한다. 기존 전체 `kubio_certificate_expires_seconds`의 0은 발급 대기 또는 인증서 없음도 뜻하므로 만료 경보에는 쓰지 않는다.

`transitions_total{risk}`는 목적 등급별 사건 수, `recoveries_total`은 정상 복귀 수다. `event_drops_total`은 인증서 로그의 큐 포화·출력 실패 수이며 `observer_lag_seconds`는 타이머 지연과 인증서 로그의 큐 진입부터 쓰기까지 관측한 최대 지연이다. 쓰기 중인 인증서 사건도 조회 시 반영한다. 앞선 일반 로그가 막힌 동안에는 인증서 쓰기를 시작하기 전까지 지연이 드러나지 않을 수 있다. 누계와 최대치는 재시작 때 초기화된다. 누락이 늘면 출력 소비자와 `server.limits.log_buffer`를 확인하고 관리 상태를 다시 읽는다. 누계만으로 과거 사이트를 복원할 수 없다.

수집 장애 경보가 먼저라면 마지막 성공 시각과 소켓, 파일 권한, exporter 상태부터 확인한다. 서버의 전환 기록, 수집기 관측, 실제 알림 수신은 각기 다르다. 짧은 위험이 수집 사이에 끝나면 누계와 로컬 사건을 확인한다.

## 인증서 장애 대응

먼저 `kubio status -c site.toml`의 `generation`과 [사이트별 인증서](tls.md#사이트별-인증서-상태)를 대조한다. `ready`나 가장 이른 만료 값만으로 특정 이름의 HTTPS 가용성을 판단하지 않는다.

| 증상 | 먼저 할 일 | 복구 확인 |
|---|---|---|
| `available=true`, `state=retry` | 서비스는 유지한다. `retry_at`과 `not_after` 사이 여유를 계산하고 장애 원인을 해결한다. 반복 reload로 재시도 대기를 줄일 수 없다. | 다음 성공 후 연속 실패 0, 새 지문, 새 전체 연결의 체인과 응답 |
| 최초 발급 대기 | 이름과 포트, 주문 상한, 챌린지 도달 여부를 확인한다. 인증 경로를 공개하거나 검증을 생략하지 않는다. | `available=true`, 올바른 SNI의 새 TLS 연결 |
| 만료 후 거절 | 해당 이름으로 새 연결을 받지 않는 장애다. 다른 사이트의 상태를 별도로 확인한다. CA·디스크를 복구하고 프로세스를 유지한다. | 자동 재시도에 성공하면 새 리프로 연결된다. 실제 만료 구간의 연결 실패는 별도 집계한다. |
| 수동 교체 거절 | 실패한 사이트 번호와 코드에 맞춰 파일을 복구한다. 이전 묶음이 메모리에 남아 있어도 손상된 파일로는 재시작이 실패할 수 있다. | 이전 체인과 키를 함께 복원한 뒤 `check` → `cert reload` → 새 연결 검증 → 필요할 때만 재시작 |
| 전체 설정 원복 | 검증된 TOML과 그 세대의 파일을 함께 복구한다. `check` 후 `reload`로 리스너·인증·원점까지 되돌린다. | 세대와 원점 순서·신원, 새 핸드셰이크, 잔여 실패 시간 확인 |

`account`·`order`는 API 도달과 계정 상태, `authorization`은 검증 요청 도달, `finalization`·`candidate`는 발급 결과·기간·이름·체인, `storage`는 디스크 여유·소유자·0700 디렉터리·0600 파일을 확인한다. `local`은 루트와 리프, `manual`은 `read_cert`·`read_key`·`key_in_static_root`·`invalid_chain`·`invalid_san`·`invalid_usage`·`invalid_validity`·`invalid_key`·`key_mismatch`를 확인한다. 오류 코드만으로 CA의 상세 원인을 단정하지 않는다. 계정 파일이나 챌린지, 원문 키와 인증 헤더를 공유하지 않는다.

`kubio metrics -c site.toml`에서 `kubio_certificate_available`·`expired`·`pending`·`retry`·`working`은 모두 `kubio_certificate_` 접두사와 숫자 `site` 라벨을 쓴다. `pending`은 ACME에서 아직 리프가 없는 상태, `working`은 작업 진행 중이다. 프로세스 전체 `kubio_acme_issue_success_total`·`kubio_acme_issue_failure_total`·`kubio_acme_renew_success_total`·`kubio_acme_renew_failure_total`은 저장 및 검증을 마친 성공과 단계별 실패를 구분한다. 취소는 성공으로 집계하지 않는다. 번호는 설정 순서에 따라 달라질 수 있다.

인증서만 바꾸면 진행 중인 주문과 원점별 실패 시각을 보존한다. 전체 설정 원복은 직전 세대의 동일 풀에서만 기록을 인계한다. 장기 연결은 예전 TLS 세션을 사용할 수 있다. 즉시 철회가 필요한 키 유출에는 발급 기관의 폐기 절차와 연결 종료 계획을 별도로 적용한다.

## 업무 실패에 따른 제외 확인

[두 원점 주문 실습](../examples/m31/README.md) · [상태·지연 조건](proxy.md#업무-실패-기간과-재선택)

1. `kubio status -c site.toml`의 `generation`과 `targets[p][t]`를 확인한다. `passive_policies[p]`가 `null`이면 M31 실패 기록 기간이 없는 풀이다. 기존 즉시 제외 여부는 설정에서 확인한다.
2. `passive_policies[p].targets[t]`의 `active_up`은 능동 점검이 허용하는지, `excluded`는 업무 실패가 새 선택을 막는지 나타낸다. 능동 점검이 없으면 `active_up`은 참이다. 두 상태가 정상이어도 허가가 소진되면 요청을 거절할 수 있다.
3. `failures`가 풀의 `max_fails`와 같으면 **그 이상**일 수 있다. `remaining_ms`는 조회 시점에 추가 실패가 없을 때 수동 제외가 풀릴 때까지 남은 시간을 올림한 값이다. 0도 기록이 남아 있을 수 있다. `contributions`는 이 세대의 총 기여 수이고 `exclusions`와 `expirations`는 수동 조건의 전환 수다. 인계 시 세대별 계수는 0부터 센다.
4. `transition`은 가장 최근 수동 제외·해제 사유다. `window_transport`, `window_status`, `window_latency`, `window_status_latency`, `expired`, `inherited`, `initial` 중 하나다. 능동 상태 변화는 `probe_policies`에서 따로 확인한다. 실제 가용성이 변할 때만 `health_down_total`·`health_up_total`이 증가한다. 만료는 다음 선택·상태 조회·점검 전환 등에서 처리하므로 로그가 실제 만료 시각보다 늦을 수 있다.
5. `kubio metrics -c site.toml`에서 `kubio_target_passive_failures`, `kubio_target_passive_max_fails`, `kubio_target_passive_excluded`, `kubio_target_passive_remaining_ms`와 `kubio_target_active_up`을 같은 풀·대상 번호로 대조한다. 프로세스 합계는 `kubio_passive_transport_total`, `kubio_passive_status_total`, `kubio_passive_latency_total`, `kubio_passive_exclusions_total`, `kubio_passive_expirations_total`이다. 기존 `upstream_5xx_total`은 실제 응답당 한 번만 증가한다.
6. 같은 평문 풀 재로드는 잔여 기간을 인계한다. 이름·주소·순서·정책 변경으로 기록이 사라지면 주 원점에 즉시 업무가 갈 수 있다. 원복 전에 각 원점에서 실제 업무 경로를 점검하고 직전 설정과 검사기를 함께 보관한다. 잘못된 설정으로 교체가 거절되면 디스크에도 검증된 파일을 돌려놓는다. 강제 재로드로 장애를 해제하는 절차에 의존하지 않는다.

## 인증된 주문의 장애 대응

[로컬 장애와 롤백 실습](../examples/m30/README.md)에서 사용하는 순서다. 먼저 요청의 추적 번호, 처리 세대, 인증 판정, 모든 원점의 수신 건수를 연결한다. 오류 출력에도 민감한 신원이 담길 수 있다. M30의 응답 절단 시험에서 Caddy 2.11.9의 오류 출력에 합성 사용자·그룹이 나타났다. 원문 헤더와 본문을 저장하거나 지원 요청에 첨부하지 않는다.

1. `status`의 `generation`과 `targets`를 해당 세대 설정의 풀·대상 순서와 대조한다. 승인 실패라면 업무 수신은 0건이어야 한다. 인증 호출도 `attempts_total`에 들어가므로 업무 수신 건수를 이 지표 하나로 계산하지 않는다.
2. 503이 늘면 가용 원점 수와 `upstream_no_healthy_total`, `upstream_limit_total`, `upstream_5xx_total`을 나눠 확인한다. 포화는 대기와 응답 본문·터널 수명을, 점검 제외는 대상별 실패·복귀 진행을 확인한다. `passive_health=false`이며 실패 기간을 생략한 풀에서는 5xx가 이어져도 점검이 정상이면 그 원점에 주문이 계속 간다.
3. 응답 헤더 전 연결 종료나 부분 응답은 처리 결과가 미정일 수 있다. 주문 식별자와 업무 저장소에서 실제 반영을 확인한다. 프록시가 재전송하지 않았더라도 자동으로 같은 주문을 다시 제출하지 않는다.
4. 교체 전 승인·거절과 각 원점의 정상 처리를 검증한다. 교체 중 이전 SSE·WebSocket과 인증 대기 요청은 이전 세대에서 완료될 수 있다. 동일 연결의 새 요청을 별도 검사한다. `retired_generations`, `active_probes`, `upstream_in_use`와 FD가 정지점으로 돌아오는지 확인한다.
5. 실패하면 아래 [설정 교체와 철회](#설정-교체와-철회) 순서로 검증된 파일을 복원한다. 생성한 TOML과 같이 쓰던 실행 파일·인증 정책까지 맞춘다. 재로드 거절 후 디스크의 잘못된 설정으로 재시작하지 않는다.

## 인증 경로 교체와 롤백

[두 원점 실습](../examples/m29/README.md)에서 공개 `/api/health`를 보호 경로로 바꾸고, 승인된 주문의 경로·업무 원점을 바꾼다. 다음 네 가지를 확인한 뒤 [설정 교체 절차](#설정-교체와-철회)를 사용한다.

1. 원본, 새 파일과 복구본을 제한된 디렉터리에 따로 둔다. `inspect`의 실행 순위와 `shadowed_by`, 인증 전후의 변환 위치, 최종 원점이 의도와 일치하는지 비교한다. `/api`, `/api/`, 관리 영역 및 공개 예외의 바로 아래 경로도 검사한다.
2. 인증 서버가 받은 GET 대상과 `X-Forwarded-Uri`를 구별한다. 원점 로그에는 자격·쿼리·신원 대신 일회성 추적 번호와 정책 번호만 기록한다. 같은 200을 보내는 원점도 있으므로 원점별 수신과 POST 본문 일치, 거절 시 업무 수신 0건을 확인한다. URI 길이 초과로 414가 발생하면 인증 전후 어느 단계인지 확인하고 공개 응답으로 우회하지 않는다.
3. 교체 직후 `status`에서 세대와 실패 계수를 읽는다. 동일한 연결에서도 다음 요청은 새 규칙을 사용한다. 기존 SSE, 승인 대기 중인 요청은 시작 당시의 규칙으로 끝날 수 있다. 즉시 철회가 필요하면 원점과 검증 서버에서 구 정책을 차단하고 장기 연결 종료를 별도로 계획한다.
4. 교체가 거절되면 실행 세대와 디스크 파일을 각각 확인한다. 잘못된 파일로 재시작하지 않는다. 복구본이 과거의 공개 경로를 되살리는지 검토한 뒤 검사·교체·재로드한다. 재로드로 복구하면 세대 번호는 증가한다. 정지점에서 `retired_generations`, `active_requests`, `upstream_in_use`, `upstream_waiting`과 연결·FD 회수를 확인한다.

## 외부 인증 장애와 복구

**먼저 보호 경로의 원점 수신을 확인한다.** [구조화 설정](config.md#외부-인증과-요청별-신원)의 경우 승인된 요청만 업무 원점에 도달해야 한다. 프록시를 우회하는 연결과 다른 사이트가 같은 원점에 신원을 제공할 수 없게 한다. 원점은 선택한 목적지 이름만 신뢰한다. 쿠키, 토큰, 사용자·그룹, 리다이렉트 대상, 쿼리를 로그에 남기지 않는다. 인증 서버·앞단 프록시의 오류 로그도 별도로 점검한다.

| 관찰 | 확인과 조치 |
|---|---|
| 401·403·로그인 302 | 인증 서버의 판정과 챌린지·Location·쿠키 개수를 대조한다. 거절된 추적 번호의 업무 수신은 0이어야 한다. |
| 502 | 인증 엔드포인트, 연결 거부·응답 절단·인증서 이름과 체인, 본문 64 KiB, 중복 신원 필드와 바이트 제한을 확인한다. 검증을 끄지 않는다. |
| 503·504 | 인증 서버의 거절인지 풀 포화·시한인지 양쪽 수신 건수로 구분한다. `upstream_in_use`, `upstream_waiting`, 연결과 시간 초과 계수를 본다. `auth_jobs_active`는 Basic 연산 전용이다. 인증 서비스 장애 시 공개 경로로 우회하지 않는다. |
| 복구 | 요청별 승인 결과를 저장하지 않는다. 새 요청으로 승인·거절을 각각 확인한다. 승인된 POST의 업무 수신은 1회, 거절은 0회다. 이전 POST를 자동 재전송하지 않는다. |

### 설정 교체와 철회

아래는 [이식 절차](migrate-cli.md#외부-인증-이식)로 준비한 별도 로컬 환경의 예다. 보호된 같은 디렉터리에서 `kubio.toml`, 새로 변환한 `next.toml`, 참조하는 인증서·키를 준비한다. 예제의 `prepare`만 실행하면 실제 원점은 없으므로 별도 기동하거나 자동 실습 `exercise`를 사용한다.

```bash
cd "$demo"
"$KUBIO" check -c kubio.toml
"$KUBIO" run -c kubio.toml
```

다른 셸에서 같은 실행 파일과 디렉터리를 지정한다. 새 이름으로 복구본을 보존하고 검사한 파일만 교체한다.

```bash
cd "$demo"
umask 077
backup=$(mktemp ./rollback.XXXXXXXX)
cp kubio.toml "$backup"
"$KUBIO" check -c next.toml && mv next.toml kubio.toml && "$KUBIO" reload -c kubio.toml
"$KUBIO" status -c kubio.toml
```

`generation`과 `reload_failure_total`을 확인한다. 실패하면 실행 중인 세대는 유지되지만 디스크는 새 파일일 수 있다. 아래는 복구본이 여전히 안전할 때만 실행한다. 이전 인증 대상에서 폐기한 세션을 받아들인다면 먼저 접근을 차단하고 양쪽 철회 정책을 맞춘다.

```bash
"$KUBIO" check -c "$backup" && mv "$backup" kubio.toml && "$KUBIO" reload -c kubio.toml
"$KUBIO" status -c kubio.toml
```

구버전으로 돌아가면 해당 버전과 호환되는 설정도 함께 복원한다. 표를 문자열로 바꾸면 원점 자격 전달과 신원 처리까지 달라진다. 재로드 후 신규 요청은 유지 연결에서도 다시 인증한다. 이미 승인된 SSE·WebSocket·gRPC는 메시지마다 재인증하지 않는다. 즉시 철회가 필요하면 해당 업무 세션과 스트림을 원점에서 종료하고 `retired_generations`, `active_requests`와 허가 반환을 대조한다. 유예 시간만으로 모든 세션의 즉시 차단을 보장할 수 없다.

## Basic 계정 교체와 복구

1. [계정 정책](config.md#basic-인증과-사용자-식별)과 보호 범위를 확인한다. 원점은 신뢰하는 프록시에서만 해당 ID를 받도록 격리한다. 직접 접근, 다른 프록시, 다른 이름이나 본문으로의 사용자명 반사는 애플리케이션에서도 통제한다. 공개 경로와 다른 사이트가 같은 원점을 사용하면 자격과 신원 헤더를 모두 제거한다.
2. 기존 바이너리, 정상 설정과 참조 파일을 보호된 디렉터리에 한 쌍으로 보관한다. 새 Caddyfile을 [별도 출력](migrate-cli.md#두-계정으로-변환과-차단-확인하기)으로 변환한다. 기존 원본과 TOML은 해시가 있으므로 0600으로 관리하고 로그·정적 루트·Git에 두지 않는다. 전환 전에 각 사용자와 bcrypt 길이 경계, 삭제할 자격과 없는 계정의 거절을 시험한다.
3. `kubio check -c 후보.toml`로 검사한다. 기존 파일의 디렉터리에서 검증한 후보를 원자적으로 교체하고 `kubio reload -c kubio.toml`을 호출한다. `kubio status -c kubio.toml`의 `generation` 증가와 `reload_failure_total`을 확인한다. 거절되면 실행 중인 세대는 유지되지만 디스크에는 잘못된 후보가 남을 수 있다. 재시작 전에 정상 파일을 복원한다.
4. 새 TLS 연결과 유지한 연결의 다음 요청, 새 HTTP/2 스트림으로 삭제한 계정·교체 전 자격의 401과 원점 도달 0건을 확인한다. 이어 새 자격으로 200과 기대한 ID 한 개를 확인한다. 비밀번호와 자격 헤더는 명령행이나 요청 덤프에 넣지 않는다.
5. 시작된 요청은 기존 세대로 마친다. `retired_generations`, `active_requests`와 `upstream_in_use`를 확인한다. SSE·터널·gRPC가 남으면 재로드만으로 즉시 철회됐다고 가정할 수 없다. 즉각 차단이 필요하면 원점의 해당 세션을 먼저 폐기하거나 격리하고, 서비스 영향 검토 후 연결 종료와 드레인을 확인한다. [실제 전환 결과](../bench/M27.md#계정-삭제와-교체)를 참고한다.
6. 복구할 때도 이미 삭제한 자격을 다시 허용하지 않는지 확인한다. 일반판 M26은 목록 키를 거부한다. 구판으로 되돌릴 때는 구판용 안전한 설정과 바이너리를 함께 사용한다. 철회 상태를 표현할 수 없으면 보호 경로를 닫은 채 유지하고 계정을 정리한다.

`auth_jobs_active`와 `kubio_auth_jobs_active`는 프로세스 전체에서 사용 중인 Basic 인증 허가 수다. 범위는 0~2이며 호출자가 취소한 뒤에도 계산 중이면 포함된다. 401 급증은 자격·realm·배포 세대와 길이 제한부터 확인한다. 503은 일반 요청·원점 허가와 인증 허가가 찬 시점을 대조한다. 503만으로 인증 과부하를 확정하지 않는다. 사용자명·헤더·원점 주소를 지표 레이블에 넣지 않는다.

## M22 전환 전 점검

[일반판과 채점 해시](../bench/results/m22/decision.json) 및 [이식 판단표](m22-matrix.md)를 확인한다. 세 서비스의 계약은 로컬에서 통과했다. 현재 운영 전환은 보류한다.

1. `check` 후 API 접두어, 대소문자, 누락 리소스, 인증 거절, 원점 수신 횟수와 Host 포트, Set-Cookie 개수를 확인한다. 알려진 정상 설정과 실행 파일을 한 쌍으로 유지한다.
2. 설정 교체 시 기존 스트림의 끝과 새 요청의 세대를 구분한다. 세대·종결·허가를 아래 지표로 대조한다. 구버전으로 돌아가면 M22 전용 키가 없는 TOML을 사용한다.
3. 지연 경보는 예정부터 본문 확인까지의 p99와 예약 누락을 함께 본다. 10ms를 넘긴 요청에 대해 같은 표본에서 D와 R을 확인한다. 서버의 요청 시간 히스토그램에는 예약 지연이 없다. OS 실행 대기 합계를 개별 요청 시간으로 쓰지 않는다. 수집 간격, 발생기와 원점 CPU, SMT 형제 활동을 함께 남긴다.
4. [분리 호스트 절차](m22-hosts.md)로 독립 검증하기 전에는 한 장비의 단기 결과만으로 운영 전환을 승인하지 않는다. [연기 목록](deferred-validation.md)을 참조한다.

[로컬 2원점 S와 대조 서비스 T](../examples/operations.toml) · [장애 리허설](../bench/M21.md) · [실행과 검산](../bench/results/m21/reproduce.md) · [원점 정책](proxy.md) · [설정](config.md)

## 안전한 변경 순서

서비스 사용자로 같은 파일 경로와 같은 실행 파일을 사용한다. 설정 디렉터리의 소유권과 접근 권한을 먼저 확인한다. `.kubio`는 0700, 제어 소켓은 0600이다. 같은 계정에는 변경 권한도 있다. 별도 계정에 수집을 맡길 때 이 소켓이나 설정 파일을 공유하지 않는다. 공개 HTTP 관리 경로는 없다.

1. 부하를 받기 전에 현재 PID, `status`의 세대와 대상 배열, 인증서 지문, S와 T의 응답 헤더·본문, `metrics` 원문을 기록한다. 마지막 정상 설정과 인증서·신뢰 루트·참조 파일을 접근 제한된 기존 버전 관리 수단에서 복원할 수 있어야 한다. Kubio는 롤백용 비밀 사본을 만들지 않는다.
2. 후보 파일은 같은 디렉터리에서 검사한다. 상대 경로 의미가 유지돼야 한다. `check`는 포트 확보나 인증서 발급을 보장하지 않는다. 검사를 통과한 버전을 해당 설정 관리 수단으로 한 번에 교체한 다음 실행 중인 서버에 원래 경로로 `reload`한다. 여러 게시자가 파일을 동시에 쓰지 않도록 한다.
3. 명령 응답, 세대 증가, 실제 응답과 대상 상태를 함께 확인한다. 포트는 유지하고 기존 연결의 다음 요청과 새 TLS 연결을 모두 시험한다. 예제의 S와 T 응답에는 `x-revision`이 있다. 리허설은 TLS 지문까지 비교한다. 로컬 명령의 30초 시한이 지났거나 제어 연결이 끊기면 적용 여부가 불명확하다. 먼저 세대와 응답을 확인한다.
4. 적용 실패 시 이전 세대가 계속 동작한다. 잘못된 파일을 그대로 두고 재시작하지 않는다. 이미 적용한 설정에서 장애가 나도 같은 복구 절차를 쓴다. 마지막 정상 버전을 모든 참조 파일과 함께 복원하고 다시 검사·적용한다. 정상 롤백도 세대가 증가한다.
5. 종료는 `stop`, SIGTERM 또는 SIGINT로 요청한다. 준비 해제와 신규 수락 중지 후 유한 요청을 기다리고 유예가 지나면 잔여 작업을 정리한다. 진행 중에는 `status`가 응답할 수 있다. 종료 로그의 `pending`, `tasks`, 스트림 종류별 `pending`과 실제 PID 종료, 소켓 삭제를 확인한다. 종료 명령의 성공은 종료 시작을 의미한다.

다음은 [재현 환경](../bench/results/m21/reproduce.md)에서 **시험용 원점 3개와 포트를 직접 확보한 경우에만** 쓰는 명령이다. Caddy와 병행할 때는 별도 루프백 포트를 사용한다. 실제 요청과 인증 정보는 복제하지 않는다. 예제 원점은 각 전용 셸에서 `"$KUBIO_WORK/origin20-target/release/rust-origin" -port 19001`처럼 19001부터 19003까지 실행할 수 있다. 시작 실패 시 중단한다. 시험 후 직접 띄운 PID만 종료한다.

```bash
cfg=examples/operations.toml
"$KUBIO" check -c "$cfg"
"$KUBIO" run -c "$cfg" &
pid=$!
# 제어 소켓이 생기고 ready=1인지 확인한다.
"$KUBIO" status -c "$cfg"
"$KUBIO" metrics -c "$cfg"
# 정상 설정을 게시하거나 이전 버전을 복원할 때마다 반복한다.
"$KUBIO" check -c "$cfg" && "$KUBIO" reload -c "$cfg"
"$KUBIO" status -c "$cfg"
for service in s t; do
  curl -q --noproxy '*' -fsS --max-time 2 -D - -H 'Host: localhost' \
    "http://127.0.0.1:18081/$service" -o /dev/null
done
"$KUBIO" stop -c "$cfg"
wait "$pid"
```

자동 리허설에서는 테스트 전용 인증서와 동적 포트로 같은 순서를 실행한다. 실행 명령은 [재현 절차](../bench/results/m21/reproduce.md)에 있다. 고정 예제의 짧은 점검 간격과 유예 시간을 운영 기본값으로 쓰지 않는다.

## 무엇부터 확인할까

| 증상 | 확인할 증거 | 대응 |
|---|---|---|
| 502 또는 연결 거절 | 접근 로그의 generation, pool, target과 health 이벤트, connect_refused, connect, transport 증가 | 실제 원점 PID, 리스너, 주소, 인증서와 이름을 확인한다. 쓰기가 이미 처리됐을 수 있으니 원점 원장을 먼저 대조한다. |
| 503 | no_healthy, limit, queue_timeout, rejected와 대상 배열 | 원점이 모두 빠졌으면 정상 대상 하나부터 복구한다. 한도가 찼으면 점유·대기와 긴 요청을 찾아 해당 서비스의 유입을 줄인다. 독립 T에도 요청을 보낸다. |
| 504 또는 본문 단절 | header_timeout, retry_budget, body_error, body_timeout, aborted와 전송 바이트 | 응답 헤더 전 지연과 전송 중 단절을 분리한다. 200 헤더 뒤 손상된 본문은 실패로 처리한다. 원점과 클라이언트의 흐름 제어 및 시간 제한을 확인한다. |
| 원점 5xx | upstream_5xx와 해당 대상의 처리 원장 | 원점 오류부터 해결한다. 점검 성공 횟수가 풀의 복귀 조건을 충족하는지, 복귀 후 사용자 요청도 실제로 받아 성공하는지 확인한다. |
| 재로드 실패 | 마지막 성공 세대, CLI 오류와 reload 이벤트 | 형식·참조 파일·키 쌍·충돌 포트·재시작 전용 한도·이전 세대 잔류 순으로 본다. 정상 버전을 다시 검증한다. |
| 잔류 또는 종료 지연 | active_requests, retired_generations, upstream_in_use, active_websocket, FD와 종료 로그 | SSE·gRPC·터널 재연결을 준비한다. 유예가 지나도 pending이 남으면 추가 배포를 멈추고 PID 상태와 작업 수를 확인한다. |

## 생존, 준비, 라우팅

`status`의 `state`는 기동 중 starting, 수락 가능 ready, 일부 대상 제외 degraded, 모든 원점 제외 unavailable, 종료 중 draining이다. 초기 기동에는 최소 필드만 존재한다. `live=1`은 제어 루프 응답, `ready=1`은 요청 수락 단계다. 전체 원점이 빠져도 로컬 파일과 다른 경로는 서비스할 수 있어 준비를 내리지 않는다. `targets` 배열과 실제 서비스별 합성 요청으로 가용성을 판단한다. 검사 직후 또는 복구 직후의 상태 조회에는 폴링 지연이 있다.

### 점검은 성공하는데 복귀하지 않을 때

1. `kubio status -c "$cfg"`의 `generation`과 `targets[p][t]`를 확인한다. 풀 번호 `p`와 대상 번호 `t`는 0부터 시작한다. `true`면 새 요청의 선택 후보에 들어간다. 실제 선택은 분산 정책과 허가 여유에 달려 있다.
2. `probe_policies[p]`가 `null`이면 능동 점검이 꺼져 있다. 켜져 있으면 `health_counting`은 적용 중인 정책이고 `passes`와 `fails`는 복귀·제외 임계값이다.
3. `probe_policies[p].targets[t]`에서 `successes`·`failures`는 정책에 관계없이 실제 연속 성공·실패 횟수다. `progress`는 다음 전환에 쓸 수 있는 횟수다. 제외 중에는 `passes`와, 가용 중에는 `fails`와 비교한다. 반대 결과가 끼면 `consecutive`는 진행 횟수를 지우고 `caddy_2_11_9`는 유지한다. 전환 직후에는 둘 다 0이다.
4. `transition`은 최초 가용 상태(`initial`), 제외 인계(`inherited`), 점검으로 복귀(`probe_success`)·제외(`probe_failure`), 일반 요청 장애로 제외(`passive_failure`)를 구분한다. 기존 `passive_health=true`이고 이미 제외된 상태에서 새 업무 장애가 생기면 마지막 전환 사유는 유지하고 진행 횟수만 무효화한다. 접근 로그와 원점 수신 기록으로 원인을 좁힌다.

예를 들어 `passes=3`인 원점을 제외한 뒤 성공·실패·성공으로 끝나면 두 정책 모두 `successes=1`이다. 연속 정책은 `progress=1`, 누적 정책은 `progress=2`다. 다음 점검도 성공하면 누적 정책에서만 다시 선택할 수 있다. [M26의 라우팅 비교](../bench/M26.md)처럼 실제 요청의 원점 도달 여부도 확인한다.

[일반 요청과 점검이 겹친 시험](../bench/results/m25/generations/generations.json)에서는 `passes=3`인데도 먼저 시작한 점검이 늦게 끝나 `successes=3`, `progress=0`, `targets[0][0]=false`였다. 그 뒤 새 점검 세 번이 연속 성공하자 `successes=6`, `progress=0`, `targets[0][0]=true`가 됐다. 재로드하면 [같은 풀의 제외 상태](proxy.md#시한과-상태-인계)를 넘겨도 진행 횟수는 처음부터 채워야 한다.

각 능동 점검 대상의 가용 여부와 위 필드는 한 번 조회할 때 같은 시점의 값을 쓴다. 다른 대상, 프로세스 누계, 별도 조회한 `metrics` 사이에는 차이가 생길 수 있다. 헤더 값은 표시하지 않는다. 관리 CLI는 `status`와 `metrics` 각각 4 MiB, 그 외 응답 1 MiB를 넘으면 오류를 반환한다.

## 지표 사전

아래는 모두 `kubio_` 접두사다. 단위 표기가 없으면 건수다. counter는 프로세스 시작 이후 누계로, 재로드를 지나 유지되고 재시작 때 초기화된다. gauge는 조회 시점의 값이다. 샘플은 원자적 전체 스냅샷이 아니므로 요청이 멎은 경계에서 원장과 맞춘다. 대상 번호는 이름순 명시 풀 다음에 구성 순서의 인라인 풀, 풀 안에서는 선언 순서로 0부터 시작한다. 번호의 의미가 바뀔 수 있어 세대별로 매핑한다.

| 타입 | 이름 | 해석 |
|---|---|---|
| gauge | live, ready, draining, generation, retired_generations, last_reload_seconds | 현재 세대는 1부터, 마지막 성공 재로드는 Unix 초이며 최초 0 |
| counter | reload_success_total, reload_failure_total, log_dropped_total | 종료 중 거절 포함. 로그 버퍼 초과 등으로 버린 이벤트 |
| counter | requests_total, completed_total, aborted, 1xx, 2xx, 3xx, 4xx, 5xx, bytes_total | 전역 허가를 얻은 요청과 모든 종결. completed는 aborted 포함 6개 합계. 바이트는 전송 계층으로 넘긴 본문 |
| histogram | request_duration_microseconds | 허가부터 응답 본문 반환 또는 중단까지 µs. 100, 500, 1000, 5000, 10000, 100000, 1000000, +Inf 상한 |
| counter | rejected_total, connection_refused_total, cancelled_total, body_errors_total, retired_aborted_total, timeouts_total, ws_timeout_total | 요청 허가 거절·드레인 중 거절, 연결 한도, 미완료 드롭, 응답 오류, 구세대 만료, 계측한 요청 시한과 터널 유휴 시한 |
| gauge | connections, busy_connections, idle_connections, active_requests, runtime_tasks, pools, upstream_in_use, upstream_waiting | 하류 TCP+QUIC, 요청·터널이 있는 연결, 나머지 연결(협상 포함), 전역 요청 허가, 런타임 작업, 살아 있는 풀, 구세대 포함 대상 허가와 대기 |
| gauge | healthy_targets, target_count, target_healthy{pool,target}, active_probes, certificate_expires_seconds | 현 세대 가용 수와 전체 수, 대상별 0/1, 점검 중인 수, 가장 이른 인증서 만료 Unix 초(없으면 0) |
| gauge | target_consecutive_probe_failures{pool,target} | 현 세대 대상별 연속 점검 실패 수. 성공 또는 새 세대에서 0. 능동 점검을 끈 대상도 0으로 표시 |
| gauge | target_consecutive_probe_successes{pool,target} | 현 세대의 연속 점검 성공 수. 실패 또는 새 세대에서 0. 진행 중 일반 요청 장애와 겹쳐 복귀에 쓰지 못한 성공도 포함 |
| gauge | target_probe_progress{pool,target} | 풀의 집계 정책에 따라 다음 전환에 유효한 횟수. 가용 중이면 실패, 제외 중이면 성공 |
| gauge | pool_health_passes{pool}, pool_health_fails{pool} | 풀별 복귀·제외 임계값. 두 임계값과 연속 성공, 전환 진행 횟수는 능동 점검을 켠 풀에만 제공 |
| gauge | pool_health_counting_caddy_2_11_9{pool} | 연속 판정 0, 전환 사이 누적 판정 1. 능동 점검을 끈 풀은 표시하지 않음 |
| counter | probe_timeouts_total | 명시한 점검 시한의 만료 수. probe_failures_total의 일부 |
| counter | probes_total, probe_failures_total | 시작한 점검과 실패한 점검. 시작 후 취소한 점검은 시작 수에만 포함 |
| counter | health_down_total, health_up_total, health_inherited_total, health_log_suppressed_total | 실제 제외·복귀 전환(수동 판정 포함), 인계한 제외, 생략된 전환 로그 |
| counter | attempts_total, retries_total, upstream_queued_total | 실제 원점 시도와 그중 재시도, 큐 진입. 인증 하위 요청 포함, 능동 점검 별도 |
| counter | upstream_no_healthy_total, upstream_limit_total, upstream_queue_timeout_total, upstream_retry_budget_total | 무가용, 포화, 대기 만료, 공통 예산 만료 |
| counter | upstream_connect_refused_total, upstream_connect_total, upstream_transport_total, upstream_header_timeout_total | 연결 거절, 기타 연결 실패, 헤더 전 통신 오류, 헤더 시한 |
| counter | upstream_upload_total, upstream_upload_timeout_total, upstream_5xx_total, upstream_invalid_upgrade_total, upstream_body_error_total, upstream_body_timeout_total | 업로드 오류와 시한, 원점 5xx, 잘못된 업그레이드, 본문 중단과 읽기 시한 |
| gauge | upstream_open_connections | 연결 수립 후 아직 닫히지 않은 전송 수 |
| counter | upstream_opened_total, upstream_closed_total, upstream_dial_skipped_total, upstream_first_headers_total, upstream_reused_total, upstream_no_headers_total | 수립·해제, 접속 전 취소, 최초·후속 헤더 수신, 헤더 수신 없이 폐기. 점검·인증·업그레이드 포함 |
| gauge | drain_pending, active_http2, active_http3, active_sse, active_grpc, active_websocket | 종료 대기 HTTP 요청과 종류별 진행 수. 터널은 101 이후 별도 |
| counter | drain_completed_total, drain_forced_total, drain_KIND_completed_total, drain_KIND_forced_total | 드레인 중 정상 완료와 강제 정리. KIND는 http2, http3, sse, grpc, websocket. 한 스트림이 여러 종류에 속하므로 합산 금지 |

점검 만료가 늘면 먼저 `kubio metrics`의 `kubio_target_healthy`와 `kubio_target_consecutive_probe_failures`를 같은 풀·대상 번호로 대조한다. 연결 거절, 연결 시한 만료, 기대 상태 불일치, 점검 전용 시한을 생략한 풀의 헤더 시한 만료는 `probe_timeouts_total`에 들어가지 않는다. 원점의 GET 또는 HEAD 수신과 헤더 송신 시각을 확인하고 일반 요청 시한을 임의로 줄이지 않는다. 복구 후 `active_probes`와 허가, 대기, 은퇴 세대가 유휴 수준으로 돌아오는지 확인한다.

예를 들어 이번 리허설의 롤백 후 요청을 멈춘 시점에는 다음처럼 읽는다. 종료 후에는 소켓이 사라져 마지막 상태는 로그로 남는다.

```text
# TYPE kubio_generation gauge
kubio_generation 3
# TYPE kubio_completed_total counter
kubio_completed_total 452
kubio_2xx 397
kubio_5xx 55
kubio_aborted 0
kubio_target_healthy{pool="0",target="0"} 1
```

Prometheus에 수집한다면 다음 식으로 같은 인스턴스의 최근 5분을 본다. 순서대로 종결 중 5xx와 중단의 비율, 히스토그램 추정 p99(밀리초), 진행 중인 드레인의 강제 정리 증가량이다. 측정 창에 재시작이 있는지 함께 확인한다.

```promql
(rate(kubio_5xx[5m]) + rate(kubio_aborted[5m])) / rate(kubio_completed_total[5m])
histogram_quantile(0.99, sum by(instance,le) (rate(kubio_request_duration_microseconds_bucket[5m]))) / 1000
increase(kubio_drain_forced_total[5m])
```

- `requests_total`의 증가량에서 `completed_total` 증가량을 빼면 진행 중 수의 변화다. 허가 전 거절은 따로 더한다. TLS 협상이나 요청 파싱 단계의 실패는 요청 원장 밖이다. 전송 계층 인계 시점을 기준으로 세므로 최종 바이트의 상대방 수신 여부는 모른다.
- 헤더 기준 재사용률은 `reused / (first_headers + reused)`의 같은 구간 델타로 계산한다. HTTP/2는 한 연결에서 여러 응답이 가능하다. 헤더 없이 끝난 연결에도 이미 원점이 처리한 요청이 있을 수 있다. Hyper 내부의 정확한 유휴 수와 폐기 사유를 이 수치로 추론하지 않는다.
- `access_log=true`일 때 stderr의 JSON 한 줄에 event=access, request_id, generation, status, elapsed_us, bytes, pool, target, retries, failure, outcome이 담긴다. 응답의 `x-request-id`와 PID로 찾는다. ID는 재시작마다 다시 시작한다. 인증과 본 요청이 겹치면 마지막으로 선택한 대상과 누적 재시도, 최근 오류를 본다. 재시도가 성공해도 이전 실패가 남는다. status는 헤더 코드(헤더 전 취소는 0), outcome은 response, upgrade, forced, retired, body_error, cancelled 중 하나다. 101 응답 후 터널 생애는 별도로 본다.
- health는 generation, pool, target, healthy, reason을 남긴다. 대상별 방향마다 초당 한 번, 프로세스당 초당 32건까지 기록한다. reload는 success와 reason, 현재 generation을 남긴다. shutdown은 completed, forced, pending, tasks, streams를 포함한다. 이 세 이벤트의 uptime_us는 로그 처리 스레드의 시작 기준 마이크로초다. 출력 지연이 있을 수 있다. 접근 로그가 꺼져도 운영 이벤트는 남는다. 버퍼가 차거나 출력이 막히면 유실될 수 있다.
- SSE는 응답 Content-Type, gRPC는 요청 Content-Type 접두사로 관측한다. 취소는 종결 프레임을 넘기지 못한 채 해제된 관측치로, 하류 연결 장애도 섞일 수 있다. 강제 종료 집계는 프로세스 드레인에서 기한이 지난 요청에 해당한다. 종료 요약의 pending과 로그 누락도 함께 본다.
