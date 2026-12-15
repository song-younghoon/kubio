# 루프백 HTTP·HTTPS 부하 발생기

Linux x86_64에서 Go 표준 라이브러리만 사용한다. `http.Protocols`를 지원하는 Go 1.24 이상이 필요하다. 직접 실행한 테스트 서버의 숫자 루프백 주소로만 GET을 보낸다. 환경변수의 프록시와 리다이렉트를 따르지 않는다. 연결은 재사용하고 자동 압축 협상은 기본으로 끈다.

## 빌드와 검사

저장소 루트에서 실행한다. 테스트는 임시 루프백 서버로 HTTP/1.1과 HTTP/2의 TLS 협상, 연결 재사용, 호스트명·ALPN 불일치 거절, 자원 제한과 중단, 출력 보존, 타임아웃·누락 집계, 구간을 넘긴 응답 처리를 확인한다.

```bash
source scripts/env.sh
go test bench/load.go bench/load_test.go
go build -o "$KUBIO_WORK/load" bench/load.go
```

`examples/hello.toml`로 직접 실행한 서버의 응답이 `ok`인지 짧게 확인할 수 있다.

```bash
"$KUBIO_WORK/load" -url http://127.0.0.1:18080/healthz -host localhost \
  -concurrency 32 -duration 1s -warmup 500ms -rate 0 \
  -sha256 "$(printf ok | sha256sum | cut -d ' ' -f1)" \
  -status 200 -type 'text/plain; charset=utf-8'
```

## 개발 중 빠른 HTTPS 비교

벤치마크 환경을 준비한 뒤 `python3 -B bench/soak.py --proto h2 --cert-dir "$KUBIO_WORK/certs" --output "$KUBIO_WORK/dev-h2.json"`을 실행한다. 서버별 1초 예열과 4초 측정을 2회 교차한다. 측정마다 연결 풀을 유지하며 2초씩 두 구간을 기록한다. HTTP/1.1은 `--proto h1`과 별도 출력 경로를 사용한다.

## HTTPS 연속 측정

아래 30분 명령과 `soak.py --continuous`는 [안정성 검증](STABILITY.md)에 이관했다.

[로컬 원점](backend.go)의 `/api`를 프록시하는 별도 시험 서버를 준비한다. `PORT`, `SERVER_PID`, `CA`, `TLS_HOST`는 해당 서버의 루프백 포트, PID, 테스트용 CA의 PEM 경로, 인증서의 DNS 이름이다. 아래는 발생기만 실행하는 예다. 각 비교 서버를 같은 조건으로 차례로 실행한다.

```bash
out=$(mktemp -d "$KUBIO_WORK/https.XXXXXXXX")
digest=$(python3 -c 'import hashlib; print(hashlib.sha256(b"0123456789abcdef"*64).hexdigest())')
"$KUBIO_WORK/load" -url "https://127.0.0.1:${PORT:?}/api" -host "${TLS_HOST:?}" \
  -ca "${CA:?}" -proto h1 -pid "${SERVER_PID:?}" -max-rss-kib 262144 \
  -concurrency 32 -rate 10000 -duration 30m -warmup 15s -timeout 3s \
  -interval 60s -intervals "$out/minutes.jsonl" \
  -sha256 "$digest" -type 'text/plain; charset=utf-8' > "$out/total.json"
```

HTTP/2는 새 출력 폴더에서 `-proto h2`로 별도 실행한다. 같은 전송 객체와 연결 풀을 예열 시작부터 측정 종료까지 유지한다. 각 분의 예정 요청 600,000건을 `ok + errors + missed`와 대조한다. `p99_ms <= 10`과 `1000 * (errors + missed) <= planned`를 분마다 확인한다. 전체 평균이 양호해도 기준을 넘긴 분은 실패로 기록한다. 중단한 연속 시험은 남아 있는 JSONL을 보존하고 새 파일에서 30분 전체를 다시 실행한다.

## 옵션과 중단 조건

| 옵션 | 조건 |
|---|---|
| `-url`, `-host` | 숫자 루프백 주소의 HTTP 또는 HTTPS URL이 필요하다. Host 기본값은 `localhost`다. TLS에서는 Host에서 포트를 뺀 이름으로 서버 인증서를 검증한다. |
| `-ca`, `-proto` | HTTPS에서만 1 MiB 이하의 CA PEM 파일을 필수로 받는다. 해당 파일의 인증서만 신뢰하며 OS 신뢰 설정은 건드리지 않는다. TLS 1.3과 체인, 이름, ALPN, 실제 응답 버전을 확인한다. `h1`이 기본이며 `h2`는 HTTPS에서만 쓸 수 있다. |
| `-concurrency` | 1~512, 기본 32. 병렬 요청과 유휴 연결의 상한이다. HTTP/2에서는 여러 요청이 TCP 연결 하나를 공유할 수 있다. |
| `-duration`, `-warmup`, `-timeout` | 측정 시간은 0초 초과 30분 이하, 예열은 0~5분, 요청 제한 시간은 0초 초과 30초 이하다. 각각 기본 1초, 0.5초, 3초다. |
| `-rate` | 기본 0이면 각 작업자가 직전 응답 직후 다음 요청을 보낸다. 1~1,000,000 정수면 초당 도착률을 고정한다. |
| `-interval`, `-intervals` | 고정 도착률에서 1초 이상의 구간 길이와 새 JSONL 파일 경로를 함께 지정한다. 측정 시간이 1~30개의 같은 구간으로 나뉘고 구간당 예정 건수가 정수여야 한다. 기존 파일은 덮어쓰지 않는다. |
| `-sha256`, `-status`, `-type` | 본문의 SHA-256 64자리 16진수가 필수다. 상태는 기본 200이다. Content-Type은 기본 미검사이고 지정하면 대소문자 구분 없이 전체를 비교한다. |
| `-gzip` | 기본값은 false다. 켜면 Go 전송 계층에서 gzip을 협상하고 실제 gzip 응답만 허용한다. 본문 크기 상한, SHA-256과 MiB/s는 압축 해제된 본문 기준이다. |
| `-max-bytes` | 응답당 검사할 바이트 수의 상한은 1~1,073,741,824이고 기본은 16 MiB다. 초과하면 실패로 센다. |
| `-pid`, `-max-rss-kib`, `-max-client-rss-kib` | 서버와 발생기 RSS 상한은 기본 1,048,576 KiB와 524,288 KiB다. 서버 PID를 생략하면 서버 지표가 0이고 발생기만 감시한다. |
| `-tree`, `-origin-pid` | M8에서 `-tree -pid <서버 PID>`로 하위 프로세스를 포함한다. 프록시 시험에서만 `-origin-pid <원점 PID>`를 추가한다. 서버와 원점에는 각각 동일한 `-max-rss-kib`를 적용한다. 이 모드에서 메모리 상한을 적용하는 기준은 아래에 설명한다. |

- 시작과 종료 시점 및 약 100ms 간격으로 `/proc`을 읽는다. 감시 중인 PID가 사라지거나 표본 RSS가 한도를 넘으면 중단한다. 표본 사이의 짧은 피크는 놓칠 수 있다. 요청별 원본을 쌓지 않고 작업자마다 고정 크기 히스토그램을 유지한다.
- HTTPS 예열을 설정했는데 성공한 요청이 하나도 없으면 측정을 시작하지 않는다. 구간 기록을 켜면 검증이 끝난 구간마다 한 줄을 쓴다. 성공이 없거나 실제 시도 중 실패가 5%를 넘은 구간은 해당 줄을 기록한 뒤 중단한다. 자원 표본이 구간 전체에서 빠지거나 쓰기 오류가 발생해도 중단한다. 중단 시 종료 코드는 2다. 지연·누락 예산만 초과한 구간은 기록을 계속한다.
- 실행이 정상 종료되어도 실패와 누락을 확인한다. 표준 출력은 측정 전체의 JSON 한 개다. 구간 파일은 0부터 시작하는 `interval_index`가 있는 같은 형식의 JSON Lines다.

## JSON 결과 해석

- `ok`는 프로토콜과 상태, 지정한 헤더, 본문 해시가 일치한 요청 수다. 전송 오류, 시간 초과, 불일치는 `errors`에 포함되며 `timeouts`는 그중 시간 초과 수다. `protocol`, `tls_version`, `alpn`에는 성공한 응답에서 관측한 값이 들어간다. `reused`는 Go `httptrace.GotConn`에서 기존 연결 사용을 확인한 성공 요청 수다. HTTPS에서는 항상 계측하고 평문에서는 `-tree`를 켜야 계측한다.
- 고정 도착률의 `planned`는 도착률과 측정 시간의 곱을 올림한 값이다. 작업자는 원자적 번호표로 예정 시각을 계산해 대기하고 밀린 요청은 순서대로 보낸다. 전체 측정 창이 닫힐 때까지 보내지 못한 건은 `missed`에 남긴다. 오류·누락률은 `(errors + missed) / planned`이다. 최대 처리량 측정은 별도 예정 수가 없어 `planned`와 `missed`가 모두 0이다.
- `p50_ms`, `p95_ms`, `p99_ms`는 성공 요청만 대상으로 한다. 고정 도착률은 예정 시각부터, 최대 처리량 측정은 전송 직전부터 본문 검증까지의 시간이다. `launch_p99_ms`는 예정 시각에서 클라이언트 호출 직전까지, `service_p99_ms`는 호출 직전부터 검증까지다. 전자에는 작업자가 이전 응답을 기다린 시간도 포함된다. 두 지표를 더해 전체 p99를 구할 수 없다. 각 2배 구간을 128개로 나눈 히스토그램에서 해당 순위 구간의 상한을 보고한다. 성공이 없을 때 나오는 0은 지연 측정값으로 쓸 수 없다.
- 전체 `seconds`는 예열을 제외하고 마지막 요청의 완료 대기까지 포함한 실측 시간이다. 구간별 `seconds`는 지정한 구간 길이다. `rps`와 `mib_s`는 각 시간당 성공 요청과 성공한 본문 전송량이다. 구간을 넘겨 완료된 응답도 예정 시각이 속하는 구간에 귀속된다. 따라서 밀린 요청이 있으면 JSONL 출력도 늦어질 수 있다.
- `cpu_s`는 발생기 프로세스의 CPU 초다. `server_cpu_s`는 서버 사용자·시스템 시간의 합이며 Linux x86_64의 100 ticks/s를 기준으로 한다. 성공당 CPU 초는 `server_cpu_s / ok`다. `rss_kib`는 종료 직전 서버 RSS다. `peak_rss_kib`, `fds`와 `peak_client_rss_kib`, `peak_client_fds`는 각각 서버와 발생기의 표본 최대 RSS와 열린 파일 수다. 자원 지표는 각 경계 직후에 얻은 표본으로 구간을 나누며 마지막 구간은 남은 응답 대기 시간까지 포함한다.

### M8 프로세스 트리 계측

`-tree`를 지정하면 `server`, `client`와 선택 항목인 `origin`을 따로 기록한다. 직결 시험에서는 `server`가 원점이다. 기존 최상위 CPU·RSS·FD 필드도 같은 범위로 계산한다. 부하 발생기의 CPU에는 요청 검증과 자원 계측 비용이 들어간다.

- `kubio-m8-*.scope`라는 이름으로 각 역할에 전용 [cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html)를 만들면 `cpu_s`는 측정 구간의 `cpu.stat` 중 `usage_usec` 차이다. `memory_current_kib`는 마지막 `memory.current`, `peak_current_kib`는 측정 구간의 표본 최댓값, `memory_peak_kib`는 기동·예열을 포함한 해당 그룹의 `memory.peak`다. 메모리 중단 기준에는 기동 이후 최고치를 적용한다. 한 시료마다 새 전용 그룹을 사용한다.
- 전용 그룹을 사용할 수 없으면 `cgroup`은 빈 문자열이고 세 메모리 값은 `null`이다. 이때 서버와 원점은 각 트리의 Linux CPU tick 합계 차를 쓰고 발생기는 `getrusage`를 쓴다. 메모리 중단 기준은 PSS 합이고 PSS를 읽을 수 없을 때만 RSS 합을 쓴다.
- 약 100ms마다 [프로세스별 통계](https://docs.kernel.org/filesystems/proc.html)를 수집한다. `peak_pss_kib`는 같은 시점의 전체 `smaps_rollup` PSS 합계 중 최댓값이다. 전체를 읽을 수 없으면 `null`이다. `peak_rss_kib`는 공유 페이지를 중복 계산하는 참고치다. `peak_fds`와 `processes`는 각각 열린 FD 합계와 프로세스 수의 최댓값이고 `samples`는 표본 수다. 열거와 읽기 사이에 프로세스가 바뀌거나 짧게 실행된 작업자가 표본에서 빠질 수 있다. PID 또는 시작 tick 집합이 바뀌면 `churn`이 참이 된다. 이 경우 특히 전용 그룹을 쓰지 않은 시료의 CPU 차이는 비교에서 제외한다.
