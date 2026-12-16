# M22 분리 호스트 검증 절차

새 시험은 [M35 역할별 준비와 판정](m35-hosts.md)을 따른다. 아래는 단일 고정 부하의 기존 입력과 검사 절차다.

[실행 도구](../bench/m22_hosts.py) · [입력 예시](../bench/results/m22/hosts.example.json) · [오프라인 검사](../bench/test_m22_hosts.py)

M22에서는 분리 호스트를 제공받지 못했다. 이 절차로 호스트를 찾거나 접속하지 않았고 실행을 예약하지도 않았다. 아래 첫 두 명령은 네트워크를 사용하지 않는다. 합성 호스트 정보와 로컬 원장으로 병합 로직을 검증한다.

```bash
source scripts/env.sh
python3 -B bench/m22_hosts.py bench/results/m22/hosts.example.json --dry-run
python3 -B bench/test_m22_hosts.py
```

## 별도 검증을 승인받았을 때 준비

역할별로 Linux x86_64, cgroup v2, taskset, 단조 시계, /proc 스케줄링 정보와 Python 3.13을 사용한다. 한 번에 합성 시료 하나만 수집한다. 세 호스트에 client, proxy, origin을 나눈다. 두 호스트라면 client만 별도로 두고 proxy와 origin은 같은 부팅 해시와 주소, 서로 다른 포트와 물리 코어를 쓴다. 같은 장비의 컨테이너 여러 개를 분리된 장비로 집계하지 않는다. 부팅 해시는 동일 커널을 거르는 보조 확인이므로 실제 물리적 분리는 인프라 담당자가 확인해야 한다.

사전 허가를 받은 격리 시험망과 해당 시험만 사용하는 RFC1918 IPv4 주소 및 빈 비특권 포트만 쓴다. 예제 주소로 접속하지 않는다. 다른 시스템에서 접근할 수 없는 네트워크여야 한다. 주소 바인딩은 인증을 대신하지 못한다. NAT 및 외부 DNS를 사용하지 않는다. 모든 역할에서 같은 소스와 검증 도구를 준비한다. 스크립트는 호스트 탐색, 원격 명령 실행, 자동 복사, 시계 및 방화벽 변경을 하지 않는다.

각 호스트에서 저장소 루트를 기준으로 디스크 작업 폴더를 만든다. 원점은 M20 원점의 임시 복사본에만 [바인딩 패치](../bench/m22bind.patch)를 추가한다. M22_BIND와 M22_PEER는 실행기가 정한다. 원점은 지정한 IP와 로컬 통계 조회 IP에서만 수락한다. 프록시는 [M22 복원 절차](../bench/results/m22/reproduce.md)에서 검증한 일반판 A, B 또는 X를 준비한다. PGO를 혼합하지 않는다.

```bash
set -euo pipefail
source scripts/env.sh
w=$KUBIO_WORK
sha256sum /proc/sys/kernel/random/boot_id

# client 호스트에서만
bash bench/build_m22tools.sh
sha256sum "$w/m22load"

# origin 호스트에서만
cp -r bench/rust-origin "$w/origin"
(
    root=$PWD
    cd "$w/origin"
    for delta in m17origin m19origin m20origin m22bind; do
        git apply --no-index "$root/bench/$delta.patch"
    done
    CARGO_TARGET_DIR="$w/origin-build" cargo build --release --locked --offline
)
sha256sum "$w/origin-build/release/rust-origin"

# proxy 호스트에서만. 이 예에서는 B를 사용한다.
sha256sum "$w/kubio-B"
```

## 입력과 실행

같은 JSON을 모든 역할에 준비한다. 예제의 `approved=false`, 과거 시각 및 가짜 해시는 실행을 막는다. 격리와 권한 확인 후 사본에만 `approved=true`, 고유 `run`, UTC 측정 시작 시각 `window_utc`, 역할별 주소·포트·CPU 번호·부팅 해시·실행 파일 SHA-256을 적는다. 포트는 1024 이상으로 정한다. client는 물리 코어 네 개, 나머지는 둘씩 사용한다. 각 코어에서 논리 CPU 하나만 지정한다. 기존 시계 동기화 기록에서 확인한 각 호스트의 UTC 오차 상한을 `clock_uncertainty_ms`에 적고 근거를 보존한다. 2ms를 넘거나 모르면 진행하지 않는다. 도구는 이 오차를 자체 측정하지 않는다.

`arm=direct`에서는 client가 원점으로 직결한다. proxy 명령을 생략한다. `arm=A`, `B`, `X`에서는 프록시를 거친다. 전용 HTTP 리스너와 `tls="off"`를 사용한다. 로컬의 TLS 사이트 예외 경로와 다르므로 호스트 간 결과를 로컬 시료와 합산하지 않는다. 풀, 허가, 재시도, 접근 로그 설정은 로컬 비교와 같다.

각자 맡은 역할 하나만 선택한다. `$w/run.json`은 같은 내용을 복사한 사본이다. 예제의 구간마다 `run`과 출력 폴더를 새로 지정하고 전체 승인 시간 안에서만 진행한다.

```bash
manifest="$w/run.json"
read -r -p '이 셸에서 수행할 역할 (origin, proxy, client) ' role
case "$role" in
    origin) binary="$w/origin-build/release/rust-origin" ;;
    proxy)
        arm=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["arm"])' "$manifest")
        case "$arm" in A|B|X) binary="$w/kubio-$arm" ;; *) exit 1 ;; esac ;;
    client) binary="$w/m22load" ;;
    *) exit 1 ;;
esac
id=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["run"])' "$manifest")
cmd=(python3 -B bench/m22_hosts.py "$manifest" --role "$role" --binary "$binary" --out "$w/$id")
"${cmd[@]}" --dry-run
```

시작 시각 18~6초 전에 각 역할의 같은 셸에서 한 번 실행한다. 한 시료의 상한은 세 역할이 동시에 준비하는 최대 18초에 측정 3초, 정리 2초와 중단 여유 2초를 더한 25초다. 1초 예열은 준비에 포함된다. 12,000 RPS, 32개 연결, 36,000개 예약을 고정한다. 이전 구간을 자동 재개하거나 새 이름으로 다시 실행하지 않는다.

```bash
/usr/bin/time -f %e -o "$w/$id/$role.time" "${cmd[@]}" --execute-id "$id"
```

## 결과 합치기

승인된 경로로 같은 구간의 역할별 `*.plan.json`, `*.json`, `*.log`, `*.time`과 client의 `tickets.bin`을 한 디렉터리에 모은다. 체크섬을 별도로 보존한다. 병합은 로컬에서만 수행한다.

```bash
python3 -B bench/m22_hosts.py "$manifest" --merge "$w/$id" > "$w/$id-summary.json"
```

- 각 경로에서 실제 TCP 연결의 로컬 주소와 상대 주소를 확인하고 예열 전에 새 연결 세 개로 Linux TCP_INFO의 평활 RTT와 HTTP 왕복 시간을 기록한다. HTTP 시간은 TCP 연결 이후 요청부터 본문 수신까지다. 이 값은 원점 처리 시간도 포함한다.
- 시료별 단조 시계는 해당 호스트 내에서만 사용한다. 제품·원점·발생기 CPU는 UTC 측정 시작 약 40ms 전부터 시작 후 3.06초까지 프로세스 사용자·커널 틱으로 기록한다. 앞뒤 여유와 틱 해상도가 있어 로컬 cgroup 채점값과 별도로 표시한다. 경계, 시계 이동, 생성기 종료가 허용 범위를 벗어나면 병합을 거절한다. 실패 시 원본은 남긴다.
- 실행 대기는 양쪽 스냅샷에 존재한 스레드의 합이다. 시작·종료한 스레드는 별도 계수한다. 0이면 커널 계측 지원 여부도 확인한다. CPU 사용률에는 SMT 형제의 다른 작업이 포함된다.
- 예약 원장과 히스토그램, 전 구간의 실제 소켓, 원점 요청 수 및 신규 연결을 대조한다. 전체 지연 상위 1%와 10ms 초과 집합에서 같은 요청의 D와 R을 산출한다. 시료당 전체 p99 10ms 이하와 실패·예약 누락 합계 36건 이하를 함께 검사한다. 프로세스 CPU나 RTT를 요청별 지연에서 빼지 않는다.
- 향후 독립 검증에 별도 시간 예산이 확보되면 원점 직결과 B/B를 먼저 검증하고 A/B 및 B/X 교차 비교를 진행한다. 이 실행기는 한 구간만 담당하며 자동 순회하지 않는다. 제품 판정에는 전체 순서와 실패·중단 내역을 함께 사용한다.
