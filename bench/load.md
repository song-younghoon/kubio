# HTTP/1.1 로컬 부하 발생기

Go 표준 라이브러리만 사용한다. 숫자 루프백 주소로 HTTP GET만 보내며 환경변수의 프록시와 리다이렉트를 따라가지 않는다. 연결은 재사용하고 자동 압축 협상은 기본으로 끈다. URL, 응답 해시, 승인된 비교 서버 PID를 지정해야 서버별 수치를 해석할 수 있다.

```sh
work=$(mktemp -d "$TMPDIR/kubio-load.XXXXXXXX")
mkdir -p "$work/cache"
GOCACHE="$work/cache" GOTMPDIR="$work" go build -o "$work/load" bench/load.go
"$work/load" -url http://127.0.0.1:8080/healthz -host localhost \
  -concurrency 32 -duration 1s -warmup 500ms -rate 0 \
  -sha256 "$(printf ok | sha256sum | cut -d ' ' -f1)" \
  -status 200 -type 'text/plain; charset=utf-8'
```

위 명령은 응답 본문이 정확히 `ok`인 실행 중 서버에서 짧게 점검할 때 쓴다. 정식 측정은 별도 예열과 반복이 필요하다.

| 옵션 | 조건 |
|---|---|
| `-url`, `-host` | HTTP 루프백 URL 필수. Host 기본값은 `localhost`다. |
| `-concurrency` | 1~512, 기본 32. 병렬 요청과 유휴 연결의 상한이다. |
| `-duration`, `-warmup`, `-timeout` | 측정 시간은 0초 초과 10분 이하, 예열은 0~5분, 요청 제한 시간은 0초 초과 30초 이하. 각각 기본 1초, 0.5초, 3초다. |
| `-rate` | 기본 0이면 각 작업자가 직전 응답 직후 다음 요청을 보낸다. 1~1,000,000 정수면 초당 도착률을 고정한다. |
| `-sha256`, `-status`, `-type` | 본문의 SHA-256 64자리 16진수가 필수다. 상태는 기본 200이다. Content-Type은 기본 미검사이며 지정하면 대소문자 구분 없이 전체를 비교한다. |
| `-gzip` | 기본값은 false다. 켜면 Go 전송 계층에서 gzip을 협상하고 실제 gzip 응답만 허용한다. 본문 크기 상한, SHA-256과 MiB/s는 압축 해제된 본문 기준이다. |
| `-max-bytes` | 응답당 검사할 바이트 수의 상한은 1~1,073,741,824이고 기본은 16 MiB다. 초과 시 실패로 센다. |
| `-pid`, `-max-rss-kib` | Linux x86_64 서버 PID를 지정하면 시작과 종료 시점 및 100ms 간격으로 /proc을 읽는다. RSS가 한도(기본 1,048,576 KiB)를 넘거나 PID가 사라지면 측정을 중단한다. PID를 생략하면 서버 지표는 0이고 이 중단 조건은 작동하지 않는다. |

## JSON 결과 해석

- `ok`는 상태, 헤더, 본문 해시가 일치한 요청 수다. 전송 오류, 시간 초과, 불일치는 `errors`에 포함되며 `timeouts`는 그중 시간 초과 수다. 실패가 있어도 JSON을 반환하므로 결과의 오류 수를 확인한다.
- 고정 도착률의 전체 요청 수는 도착률과 측정 시간의 곱을 올림한 값이다. 작업자는 원자적 번호표로 예정 시각을 계산해 대기하고 밀린 요청은 순서대로 보낸다. 측정 창이 닫힐 때까지 보내지 못한 건은 `missed`에 남긴다. 오류·누락률은 `(errors + missed) / (ok + errors + missed)`이다. 도착률이 높으면 타이머 해상도와 발생기 CPU가 한계가 될 수 있다.
- `p50_ms`, `p95_ms`, `p99_ms`는 성공 요청만 대상으로 한다. 고정 도착률은 예정 시각부터, 최대 처리량 측정은 전송 직전부터 본문 검증까지의 시간이다. 각 2배 구간을 128개로 나눈 히스토그램에서 해당 순위 구간의 상한을 보고한다. 성공이 없을 때 나오는 0은 지연 측정값이 아니다.
- `seconds`는 예열을 제외하고 마지막 전송의 완료 대기까지 포함한 실측 시간이다. `rps`와 `mib_s`는 이 시간당 성공 요청과 성공한 본문 전송량이다.
- `cpu_s`는 발생기 프로세스의 CPU 초다. `server_cpu_s`는 서버 사용자·시스템 시간의 합이며 Linux x86_64의 100 ticks/s를 기준으로 한다. 성공당 CPU 초는 `server_cpu_s / ok`다. `rss_kib`는 종료 직전 RSS다. `peak_rss_kib`, `fds`는 측정 중 표본에서 관측한 최대 RSS와 최대 열린 파일 수다. 짧은 피크는 놓칠 수 있다.
