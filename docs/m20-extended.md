# M20 이후 장시간 검증을 수동으로 시작하는 방법

**M20에서 L4는 실행하거나 예약하지 않았다.** 사용자가 별도로 지정한 과제만 한 번에 하나씩 실행한다. [실행기](../bench/m20_extended.py)는 단기 평가와 연결되지 않는다. 이 문서의 시간은 실행 계획에서 계산한 예상치다. 빌드 시간과 중단으로 폐기한 시료를 다시 측정할 시간은 따로 잡는다.

## 과제와 시간

| `--task` | 대상과 독립 실행 단위 | 예상 경과 |
|---|---|---:|
| `formal` | K·C·N·T의 1 KiB HTTP/1.1 동시 32, 12,000 RPS, HTTPS h2. 반복당 원점 직결 1회와 4종 × 3조건을 5회 | 65구간, 4,946초 |
| `tuned` | 같은 네 제품, 같은 순서와 시간. 유휴 원점 연결 총한도만 각 32개에서 64개로 확대 | 65구간, 4,946초 |
| `rate` | `--rate` 한 지점에서 네 제품과 직결 대조를 5회. 직결은 최대 처리량 확인용 | 25구간, 지점당 1,906초 |
| `steady` | Kubio·Caddy 각 15초 예열과 HTTPS h2 10,000 RPS 30분. 제품마다 한 풀로 분별 기록 | 2구간, 약 61분 |
| `memory` | Kubio 한 PID에 유휴 HTTP 연결 10,000개를 만들고 API 부하를 가한 뒤 해제와 휴지기를 48회 반복 | 약 92분 |
| `failure` | Kubio에 원점 장애와 복구, POST 중복, 응답 중 재로드, 설정 실패 시 복원 등 기능 검사 두 묶음을 150회 | 회당 15초 가정, 약 38분 |
| `connections` | Kubio·Caddy, 유휴 HTTP·활성 프록시·유휴 TLS·h2 스트림, 512·1,024·2,048·4,096·8,192·10,000개를 5회 교차 | 240구간, 순수 부하 5시간, 준비 포함 약 6시간 |

네 제품 비교는 M19 일반 배포판 K와 고정된 Caddy, NGINX OSS, Traefik Proxy를 사용한다. [기존 비교 실행기](../bench/m8.py)가 Rust 원점과 Go 발생기를 고정하고 매회 시작 제품을 한 칸씩 옮긴다. 15초 예열과 60초 측정, 구간당 준비·기동·검사·종료 1초, 공통 여유 6초로 추정한다. 상한은 명령당 14,400초이고 중단 전 경과를 차감한다. 선택형 P와 비교하거나 M20 단기 시료에 합치는 용도로 사용하지 않는다. 이 실행기의 h2는 M20의 실제 TLS 연결 수와 워커 분포를 따로 검증하지 않는다.

`formal`과 `tuned`는 별도의 표로 보고한다. [제품별 설정](../bench/products.py)을 기준으로 NGINX는 워커당 16개에서 32개로, 나머지는 원점당 32개에서 64개로 바꾼다. NGINX는 워커 2개의 사설 풀이므로 한쪽에 몰리면 총한도 일부만 쓰게 된다. 각 제품에 한 가지 공통 변경 기회를 주며 기능·보호 정책은 유지한다. 실제 생성된 설정과 유휴 한도는 원본의 `meta.templates`에서 대조한다.

## 별도 승인 후 준비

저장소 루트에서 [M8 준비 조건](../bench/README.md#준비)과 [M19 배포 해시](../bench/results/m19/m20.json)를 확인한다. Linux x86_64, 물리 코어 6개 이상, CPU 0~5가 서로 다른 물리 코어이고 8·9가 2·3의 SMT 형제인 배치가 기준이다. 기존 검증을 마친 바이너리와 Python의 h2 의존성을 준비한다. 운영 환경 변경이나 제품 재빌드는 필요 없다. 실행기가 제품을 내려받지 않는다.

```bash
source scripts/env.sh
export KUBIO="$PWD/dist/m19/general/kubio"
# CADDY, NGINX, TRAEFIK 환경변수에는 보유한 고정 실행 파일의 절대 경로를 지정한다.
# 변수가 없으면 KUBIO_WORK의 caddy, nginx, traefik을 사용한다.
l4dir=$(mktemp -d "$KUBIO_WORK/m20-l4.XXXXXXXX")
printf 'KUBIO_WORK=%s\nl4dir=%s\n' "$KUBIO_WORK" "$l4dir"
```

네 제품 비교에는 아래 Rust 원점과 `load`가 필요하다. `memory`에는 `load`와 `capacity-origin`이 필요하다. 이미 같은 소스의 전용 도구가 준비돼 있으면 그대로 쓴다. 다른 측정 도구를 덮어쓰지 않도록 새 작업 디렉터리에서 준비한다. `steady`와 `connections`는 기존 실행기가 Go 도구를 부하 전에 별도 디렉터리에 빌드한다.

```bash
cargo build --release --locked --manifest-path bench/rust-origin/Cargo.toml --target-dir "$KUBIO_WORK/origin-target"
go build -o "$KUBIO_WORK/load" bench/load.go
go build -o "$KUBIO_WORK/capacity-origin" bench/capacity_origin.go
```

`memory`와 `connections`는 [연결 자원 예산](../bench/connections.md)에 맞게 FD 32,768개, 충분한 로컬 포트와 메모리가 확보된 시험 환경을 쓴다. `memory`는 현재 프로세스의 FD 한도를 올리지 않는다. 자원이 부족하면 중지하거나 건너뛴 구간을 별도 표시한다. 인증서는 모두 로컬 시험용이고 유효 기간은 하루다. 키는 결과 공개 대상에서 제외한다.

## 실행과 재개

아래에서 승인받은 한 줄만 선택해 Bash 배열에 저장한다. 배열에 값을 넣어도 부하는 시작되지 않는다.

```bash
job=(--task formal --output "$l4dir/formal.json")
job=(--task tuned --output "$l4dir/tuned.json")
job=(--task rate --rate 12000 --output "$l4dir/rate-12000.json")
job=(--task steady --output "$l4dir/steady.json")
job=(--task memory --output "$l4dir/memory.json")
job=(--task failure --output "$l4dir/failure.json")
job=(--task connections --output "$l4dir/connections.json")
```

신규 실행은 첫 명령의 설정과 시간을 확인한 뒤 둘째 명령으로 시작한다. 작업명과 출력명을 바꿀 때마다 새 계획을 만든다.

```bash
python3 -B bench/m20_extended.py --profile extended "${job[@]}" --dry-run
python3 -B bench/m20_extended.py --profile extended "${job[@]}" --run-l4
```

중단되면 원인을 먼저 확인한다. 같은 셸과 작업 경로, 같은 배열에서만 다음 두 명령을 사용한다. 본 측정 전에 종료되어 결과 파일이 아직 없다면 기존 계획을 유지한 채 신규 실행 절차를 따른다.

```bash
python3 -B bench/m20_extended.py --profile extended "${job[@]}" --resume --dry-run
python3 -B bench/m20_extended.py --profile extended "${job[@]}" --resume --run-l4
```

`*.plan.json`은 제품·도구·입력 해시, CPU 배치, 동일 부팅 여부, FD와 cgroup 제한을 대조한다. 알려진 제품 해시가 다르거나 계획이 바뀌었거나 이미 완료된 경우 거부한다. 환경이나 인증서가 달라지면 이전 파일을 보존하고 새 출력으로 시작한다. 중단한 구간은 완료 시료에 합치지 않는다. `complete`는 예정 분량을 기록했다는 표시다. 품질 판정은 별도로 수행한다.

## 판정과 미검증 범위

- `formal`, `tuned`, `rate`는 개별 파일에 `python3 -B bench/report.py FILE`을 실행한다. 고정 도착률에서 예정 시각부터 검증 완료까지 p99 ≤ 10 ms, (오류 + 누락) / 예약 ≤ 0.1%를 매회 충족해야 한다. 12,000 RPS에서 시작해 네 제품 모두 같은 지점을 2배씩 올리고, 최저 지점에서도 실패하면 절반으로 낮춘다. 제품별 통과·실패 경계가 생기면 중간 지점을 1,000 RPS 간격까지 좁힌다. 매번 `--rate`와 출력 파일의 숫자를 함께 바꾼다. 발생기나 원점이 한계에 닿거나 통과 여부가 단조롭지 않으면 관측 범위만 공개한다.
- `steady`는 [기존 지속 실행기](../bench/soak.py)의 Go 원점을 사용한다. 중단한 제품은 30분 전체를 새 풀로 측정하고 이전 분별 기록은 별도 보존한다. 각 제품의 `failed_intervals`가 비어 있고 프로토콜과 합계가 일치해야 한다.
- `memory`는 한 PID와 원점을 유지한다. 매회 연결 1만 개 위에 HTTP/1.1 API 10,000 RPS를 15초 예열하고 60초 측정한다. 연결 해제 직후와 35초 휴지 후 RSS·FD·원점 TCP 수, 휴지 후 PSS, 다음 부하 p99를 대조한다. 구간 상한은 240초다. 재개 시 이전 PID의 기록은 `interrupted`에 두고 48회를 처음부터 수행한다. 모든 회차의 본문과 재접속, `slo`, 자원 회복 여부를 확인한다. 사이에 휴지기가 있으므로 한 시간 연속 부하와 24시간 검증은 계속 연기한다.
- `failure`는 `tests/proxy.py`와 `tests/reload.py`의 종료 상태와 로그를 기록한다. 각 스크립트 상한은 60초다. 중단된 묶음은 두 검사 모두 다시 실행하고 완료된 로그의 해시를 검증한다. 개별 프로세스를 새로 기동하므로 같은 PID에서 재로드로 메모리가 누적되는지는 확인할 수 없다. 중단 사유와 과거 실패 로그도 보고한다.
- `connections`는 `python3 -B bench/capacity.py FILE`로 단계별 유지 수, 해제와 재접속, 본문 검증, API 품질을 확인한다. 중단·건너뛴 단계만 다시 시도하고 죽은 연결을 새 연결로 대체해 유지 성공으로 세지 않는다. 단계별 상한은 240초다. 두 제품의 지속·연결 진단은 네 제품 순위에서 제외한다.

[연기 목록](deferred-validation.md)과 해당 작업의 계획, 원본, 로그, 재개 이력을 함께 보관한다. 부하를 전혀 시작하지 않는 검사는 `python3 -B -m unittest discover -s bench -p test_m20_extended.py`로 수행한다.
