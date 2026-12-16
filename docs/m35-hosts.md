# M35 분리 호스트에서 서비스 전환 리허설하기

[제품 평가](../bench/M35.md) · [입력 예시](../bench/results/m35/hosts.example.json) · [실행기](../bench/m35_hosts.py) · [오프라인 검사](../bench/test_m35_hosts.py) · [이전 M22 절차](m22-hosts.md)

## 지금 할 수 있는 검사

| 검사 | M35 판정 |
|---|---|
| 권한과 역할을 검사하고 합성 원장을 병합 | 네트워크 없이 검산. 준비 여부만 평가한다. |
| 같은 Linux의 루프백에서 역할별 시작·인계·대조 | `loopback`으로 분리. 로컬 X/K 성능 표본에도 합치지 않는다. |
| 발생기·제품·원점의 독립 장비 측정 | **미실행**. 별도 승인된 시험망과 물리 장비가 필요하다. |

저장소 루트의 Bash에서 아래 명령으로 입력과 전체 순서를 확인한다. M22 입력과 검산기는 그대로 남겨 뒀다. 준비된 Python 환경은 [M35 재현 안내](../bench/results/m35/reproduce.md)를 따른다. 두 예시는 승인되지 않은 합성 값이다. 이 단계는 네트워크 소켓을 열지 않는다.

```bash
set -euo pipefail
source scripts/env.sh
w=$KUBIO_WORK
example=bench/results/m35/hosts.example.json
python3 -B bench/m22_hosts.py bench/results/m22/hosts.example.json --dry-run
python3 -B bench/test_m22_hosts.py
python3 -B bench/m35_hosts.py "$example" --dry-run > "$w/preview.json"
python3 -B bench/m35_hosts.py "$example" --generate "$w/preview"
python3 -B bench/test_m35_hosts.py
```

## 루프백에서만 명령 연습

[로컬 실행기](../bench/m35_run.py)의 `hosts` 단계가 아래 두 실행을 순서대로 호출한다. 같은 시험에서는 한 경로만 사용한다. 실제 실행에는 물리 코어 6개와 OpenSSL, taskset, Python 3.13, [일반판 K와 로컬 발생기·원점의 빌드](../bench/results/m35/reproduce.md)가 필요하다. 외부용 바인딩 패치는 적용하지 않는다.

```bash
export KUBIO="$w/K/target/release/kubio"
export M35_LOAD="$w/m22load"
export M35_ORIGIN="$w/origin20-target/release/rust-origin"
practice=$(mktemp -d "$w/m35.practice.XXXXXXXX")
cmd=(python3 -B bench/m35_hosts.py "$example" --practice "$practice/hosts")
"${cmd[@]}" --dry-run
"${cmd[@]}"
python3 -B bench/m35_hosts.py "$example" --audit-practice "$practice/hosts"
```

루프백 전용 명령은 입력 예제의 주소를 모두 `127.0.0.1`과 임시 포트로 교체한다. F와 S 두 구간을 순서대로 확인한다. 이 경로의 발생기는 물리 코어 1개를 쓰며 구간 시작 전 대기 시간도 짧다. 결과에는 항상 `loopback`을 기록한다. H·W의 분리 실행 경로는 오프라인 합성 검산만 했다. 로컬 제품 평가에서 측정한 H·W는 별도다.

첫 연습에서는 TLS 서버 이름을 명시하려고 직접 만든 클라이언트 소켓이 Python `HTTPConnection.connect()`의 TCP_NODELAY 설정을 건너뛰었다. POST 15건의 출발 후 완료 시간이 40.73~41.94ms였고 마지막 POST가 3초 창보다 31.74ms 늦게 끝났다. UTC 배출 한도 20ms를 지키지 못해 병합을 거절했다. 실습기에서 TLS 연결 직전에 해당 소켓 옵션을 복원했다. 단위 시험은 실제 소켓을 열지 않고 옵션 설정을 확인한다. [첫 시도](../bench/results/m35/hosts.wall.json)의 원장과 [실습기 복원 패치](../bench/results/m35/hosts-to-attempt1.patch)를 보존했다. [재실행](../bench/results/m35/hosts-2.wall.json)에서는 같은 K와 같은 한도에서 F 36,000건, S 정상 응답 285건·예상 거절 15건과 별도 SSE를 확인했다. S의 POST 15건은 출발 후 0.38~1.07ms, 배출은 0.059ms였다. 당시 패킷을 캡처하지 않아 개별 ACK 시점은 알 수 없다.

## 독립 장비 시험의 입력과 예상 시간

다음 단계는 운영자가 **별도의 격리 시험망과 범위·시간 승인을 받은 후** 진행한다. 새 구간을 자동으로 시작하는 기능은 없다. 공인 인증서·운영 키·고객 요청은 쓰지 않는다. 외부 접근이 차단된 동일 시험망의 전용 RFC1918 IPv4 주소와 비특권 포트만 사용한다. 중간 NAT·프록시·방화벽·OS 시계 변경·신뢰 등록은 하지 않는다. 주소만으로 상대의 권한을 보장할 수 없다.

| 구간 | 통신과 입력 | 기본 순서 |
|---|---|---|
| F | HTTP/1.1 재사용 32개, 1 KiB, 12,000 RPS, 36,000개 예약 | 직결, K/K, X/K 네 쌍 |
| W | 같은 프록시에서 폐쇄형 128개. 예약 수 0 | 직결, K/K, X/K 네 쌍 |
| H | 같은 프록시에서 폐쇄형 32개. 예약 수 0 | 직결, K/K, X/K 네 쌍 |
| S | K에서 HTTPS 연결 4개와 SSE 1개, 인증기·A/B·정적 웹 | 정상 혼합 서비스 1구간 |

세 조건의 직결 3구간 → 조건별 동일판 6구간 → 조건별 XK·KX·KX·XK 24구간 → S 순서다. 한 구간마다 최대 18초 준비(예열 1초 포함), 채점 3초, 정리 2초, 중단 여유 2초를 쓴다. 다음 구간까지 여유 5초를 더한 30초 간격으로 총 34구간 **17분**을 확보한다. 도구 설치와 파일 이동·검산 시간은 별도다. 승인된 과거 원인 분석이 필요하다면 `historical=true`에 한해 S 직전 AX·XA·XA·AX 및 RAX·AXR·XRA를 각 조건에 추가한다. 85구간 **42분 30초**다. 과거 [A·X·R 빌드 기준](../bench/results/m22_5/reproduce.md)을 확인하고 모두 일반판을 쓴다.

F·W·H는 M22 분리 호스트의 `tls="off"` 전용 HTTP 리스너를 그대로 사용한다. 로컬 주 비교의 수동 TLS 사이트에 둔 HTTP 예외 경로와 다르다. 두 경로 모두 유휴 연결 32개, 허가 128개, 대기·재시도 0, 접근 로그 끔을 사용한다. S는 [동일한 주문 TOML](../examples/m35/orders.toml.in)과 [요청 순서](../examples/m35/workload.py)를 쓰되 별도 인증기 프로세스와 표준 라이브러리 HTTPS/1.1 발생기를 쓴다. 시험망용 일회성 세션, 인증된 SSE, 정적 웹, 승인·거절과 사용자·그룹 전달을 정상 부하에서 대조한다. 원점 A에만 업무 요청이 가고 점검은 A와 B 모두에 도달해야 한다. 장애 주입·교체·롤백은 [로컬 통합 실습](../examples/m35/README.md)에서 검증한다.

## 역할별 준비

1. Linux x86_64, cgroup v2, `/proc`과 SMT 토폴로지를 읽을 수 있는 일반 계정으로 각 장비의 같은 커밋에서 환경을 준비한다. `source scripts/env.sh` 후 같은 셸에서 `w=$KUBIO_WORK`를 설정한다. 결과와 증빙은 접근을 제한한 디스크에 보관하고 Git에 넣지 않는다.
2. **client** 장비에 물리 코어 4개, **proxy** 장비에 2개, **origin** 장비에서 원점용 2개와 **auth** 전용 1개를 할당한다. 각 코어의 논리 CPU 한 개씩을 오름차순으로 지정한다. 같은 코어의 SMT 형제도 다른 역할에 쓰지 않는다. 두 장비라면 발생기는 독립 장비, proxy·origin·auth는 같은 장비에서 서로 겹치지 않게 구성한다.
3. 실제 메모리와 CPU 할당량, 네트워크 용량, 동기화 상태와 시험망 격리를 먼저 확인한다. `sha256sum /proc/sys/kernel/random/boot_id`로 역할별 부팅 해시를 기록하고 격리망에서 실제 사용 가능한 주소와 포트를 정한다. 동일 커널의 컨테이너나 네임스페이스는 같은 장비로 기록한다. 부팅 해시가 달라도 같은 물리 장비라면 분리 근거가 되지 않는다.
4. client에서 `bash bench/build_m22tools.sh`로 `$w/m22load`를 만든다. proxy에는 같은 빌드 옵션으로 재구축한 승인 대상 `$w/kubio-K`, `$w/kubio-X`를 준비한다. 필요한 경우에만 `$w/kubio-A`, `$w/kubio-R`을 추가한다. origin에는 아래 바인딩 패치가 필요하다. 승인받은 사설 주소와 해당 구간의 상대 주소는 도구가 지정한다.

```bash
root=$PWD
cp -r bench/rust-origin "$w/origin"
(
    cd "$w/origin"
    for delta in m17origin m19origin m20origin m22bind; do
        git apply --no-index "$root/bench/$delta.patch"
    done
    CARGO_TARGET_DIR="$w/origin-build" cargo build --release --locked --offline
)
sha256sum "$w/origin-build/release/rust-origin"
```

S용 일회성 자료를 격리된 준비 장비 한 곳에서만 만든다. `leaf.pem`과 `leaf.key`는 proxy에, `leaf.pem`과 `seed`는 client에, `seed`만 auth에 승인된 방법으로 전달한다. S의 origin에는 자료가 필요 없다. 파일 위치는 각 장비의 `$w/fixture`다. 디렉터리 0700, 키와 시드 0600을 지킨다. 두 합성 이름의 SAN을 가진 시험 리프를 해당 클라이언트의 TLS 컨텍스트에서만 신뢰한다.

```bash
umask 077
python3 -B bench/m35_hosts.py "$example" --new-fixture "$w/fixture"
sha256sum "$(readlink -f "$(command -v python3)")"
```

## 명세와 승인 근거

준비 장비에서만 `cp "$example" "$w/run.json"`으로 시작한다. 역할별 준비를 마친 뒤 검토한 사본과 아래 두 증빙 파일을 각 장비의 같은 상대 위치로 전달한다. 실제 주소·장비 식별자·증빙·키는 저장소에 추가하지 않는다.

- `run`은 영문·숫자·하이픈·밑줄 6~48자의 새 식별자다. `window_utc`는 첫 구간의 측정 시작 UTC 초(`YYYY-MM-DDThh:mm:ssZ`)다. 모든 장비에서 사전 준비가 가능한 시점을 정한다. `service_rps`는 로컬 예비 결과를 참고하여 50 또는 100으로 고정한다. 서비스 SLA로 해석하지 않는다.
- `ip`, `port`, `cpus`, `boot_sha256`를 채운다. proxy의 `port`는 F·W·H에서 평문, S에서는 HTTPS다. S에서만 proxy의 `http_port`로 평문을 따로 바인딩한다. origin의 `port`와 `second_port`는 S에서 각 A와 B다. auth의 IP와 부팅 해시는 origin과 같다.
- 각 파일의 SHA-256을 기록한다. client와 origin은 `sha256`에 일반 성능 시험기, S에서 Python으로 실행할 세 역할은 `python_sha256`에 그 장비의 인터프리터, proxy는 `builds`에 K·X 및 선택한 경우 A·R을 쓴다. 쓰지 않는 A·R 키는 삭제해도 된다. `--new-fixture`의 두 출력값을 `cert_sha256`, `session_seed_sha256`로 옮긴다.
- `$w/proof/hardware.json`과 `$w/proof/clock.json`에는 같은 `run`, 검토가 끝난 `verified` 불리언, 장비 배치와 동기화 기록의 참조명 `source`, 역할별 부팅 해시 객체 `boot`를 넣는다. 각 객체의 키는 모두 `client`, `proxy`, `origin`, `auth`다. 첫 파일에 역할별 물리 장비 구분자 객체 `physical`, 둘째 파일에 역할별 UTC 오차 상한(ms) 객체 `error_ms`를 추가한다. 확인된 오차는 양수이고 모든 장비에 대해 `clock_uncertainty_ms` 이하, 최대 2ms여야 한다. 동기화가 불확실하면 중단한다.
- 증빙의 SHA-256을 각각 `hardware_evidence_sha256`, `clock_evidence_sha256`에 기록한다. 담당자의 별도 확인과 시험 승인 후에만 사본의 `approved`와 `isolated`를 true로 설정한다. 실행기는 증빙과 명세의 일관성만 검사한다. 물리 장비를 직접 탐색하거나 시계 오차를 교정하지 않는다.

## 한 구간을 직접 실행하기

각 장비에서 파일 인계 후 명세를 검토하고 생성한다. 원본의 설정 해시는 TOML 문자열을 JSON으로 표준화한 뒤 계산한 값이다. 생성한 TOML과 역할별 입력은 검토용으로 쓴다. 실행할 때는 명세와 고정 템플릿으로 임시 경로에 재생성한다.

```bash
manifest="$w/run.json"
tool=(python3 -B bench/m35_hosts.py "$manifest" --proof "$w/proof")
"${tool[@]}" --dry-run > "$w/plan.json"
"${tool[@]}" --generate "$w/inputs"
mkdir -m 700 "$w/records"
```

직결은 origin·client, 프록시는 origin·proxy·client, S는 origin·auth·proxy·client를 각 셸에서 담당한다. 작업 번호는 1부터 시작한다. 해당 구간의 역할·바이너리·시각은 생성한 계획에서 가져온다. 같은 셸과 같은 cgroup을 유지한다.

```bash
read -r -p '구간 번호 ' number
read -r -p '담당 역할 ' role
read -r id case_name arm < <(
  python3 - "$w/plan.json" "$number" "$role" <<'PY'
import json, sys
job = json.load(open(sys.argv[1]))["jobs"][int(sys.argv[2])-1]
assert sys.argv[3] in job["roles"]
print(job["id"], job["case"], job["arm"])
PY
)
case "$role/$case_name" in
    proxy/*) binary="$w/kubio-$arm" ;;
    client/S|origin/S|auth/S) binary=$(readlink -f "$(command -v python3)") ;;
    origin/*) binary="$w/origin-build/release/rust-origin" ;;
    client/*) binary="$w/m22load" ;;
    *) exit 1 ;;
esac
cmd=("${tool[@]}" --job "$number" --role "$role" --binary "$binary"
     --out "$w/records" --fixture "$w/fixture")
"${cmd[@]}" --dry-run
```

모든 역할에서 부팅 ID·해시·코어·설정·시각을 확인한 후 같은 구간의 시작 **18~6초 전**에 한 번만 실행한다. 같은 장비의 두 역할은 별도 셸에서 실행한다. 구간 사이에는 자동 순회하지 않는다. 다음 구간의 사전 점검은 이전 채점에 겹치지 않게 준비한다.

```bash
"${cmd[@]}" --execute-id "$id"
```

### 인계·검산·정리

각 장비의 `$w/records/$id/` 아래 역할별 `*.plan.json`, `*.json`, `*.log`와 F의 `tickets.bin.gz`를 별도 승인된 방법으로 병합 장비 `$w/joined/$id/`에 모은다. 체크섬은 원본에서 만들어 인계하고 대조한다. 병합기는 구간별 디렉터리에 역할당 계획과 최종 원장 한 개씩만 허용한다. 추가 요약·설정이나 이전 구간은 섞지 않는다. 개별 병합은 각 구간 종료 후, 전체 검산은 승인된 모든 구간이 끝난 뒤 한다.

```bash
"${tool[@]}" --job "$number" --merge "$w/joined" > "$w/$id.summary.json"
"${tool[@]}" --verify-all "$w/joined" > "$w/all.summary.json"
python3 -B bench/m35_split_report.py "$manifest" "$w/joined" --proof "$w/proof" > "$w/comparisons.json"
```

- [전체 비교기](../bench/m35_split_report.py)는 역할별 원본과 증빙을 다시 확인한 후 로컬과 같은 네 쌍의 경보 기준을 적용한다. 조건별 K/K와 직결 여유를 함께 확인한다. CPU 틱 해상도가 부족하면 해당 비교는 미확인이다. R은 보조 진단에만 사용한다. 오프라인 검사는 `python3 -B bench/test_m35_split_report.py`로 실행한다.
- 생성기 단조 시각으로만 예약·출발·완료와 배출을 계산한다. F는 로컬 비교와 같은 [원장 검산](../bench/m22_report.py)과 [히스토그램·소켓 검산](../bench/m20_counts.py)을 쓴다. W와 H는 예약 원장이 없어야 한다. 품질 경보와 비정상 응답을 별도로 확인한다. S는 요청 순번과 인증·업무별 영수증을 맞춰 403과 성공을 구분한다. S의 CPU/성공에는 거절 처리, 점검과 SSE의 CPU도 포함된다.
- CPU는 각 호스트에서 UTC 창 약 40ms 전부터 끝난 뒤 60ms까지 프로세스 틱으로 측정한다. 로컬 주 비교의 cgroup 측정치와 직접 합치지 않는다. 양 끝의 동일 태스크 실행 대기만 합산하며 중도 생성·종료 수를 따로 남긴다. 시작 전 연결 세 개마다 TCP_INFO 평활 RTT를 확인한다. F·W·H는 HTTP 요청부터 본문 수신까지도 기록한다. S의 준비는 TCP까지만 확인하고 실제 요청에서 TLS를 검증한다. 이 RTT를 요청별 지연에서 빼지 않는다.
- 종료가 UTC 기준 창 끝보다 20ms 이상 늦거나 동기화·배출·송수신 자료가 맞지 않으면 병합을 거절한다. 수동 실행이 늦은 경우에도 성공으로 대체하지 않는다. 역할·구간 혼합과 승인 근거 불일치를 먼저 점검한다. `three-attested`는 물리 장비 3개에 대한 확인을 전제로 하고 `partial-two-attested`는 발생기만 분리한 결과다. 두 판정을 섞지 않는다.
- 실행 실패가 발생하면 다음 구간을 시작하지 않는다. 직접 실행한 다른 역할만 종료하고 실패한 원장, 로그, 시각 및 종료 코드를 보존한다. 운영 환경을 수정하지 않는다. 시험 계정이 만든 프로세스와 소켓만 확인하고 일회성 키·시드와 임시 자료를 폐기한다. 재개할 때는 남은 승인 범위를 확인하고 새 시각·식별자·출력 위치와 증빙으로 다시 사전 점검한다. 중단된 계획의 일부를 다른 계획에 합치지 않는다. 새 전체 계획을 승인받지 못하면 개별 구간만 남기고 전체 판정을 보류한다.
