# 벤치마크 실행과 해석

## M27 다중 사용자 Basic 인증과 기존 계정 이식

[실서버 결과](M27.md)와 [오프라인 검산](results/m27/reproduce.md)을 확인한다. `bench/m27_verify.py`는 실제 비밀값이나 서버 실행 없이 원점 영수증과 세대별 상태를 재검산한다. 새 HTTPS 47개와 공유 원점 5개, 기존 계약 46개의 분모를 따로 유지한다. 도구 실행 시 계정과 키는 전용 임시 디렉터리에서만 생성한다.

## M26 점검 횟수와 라우팅 비교

[결과](M26.md) · [검산과 재현](results/m26/reproduce.md). `m26_model.py`로 M25 직렬 기대값을 고정하고 `m26_verify.py`로 새 입력·전환·수신·세대와 중첩 순서를 대조한다. 실서버를 띄우지 않고 검산할 수 있다. 2.11.9와 같은 완료 순서에서의 전환을 평가하며 처리량이나 운영 전환의 근거로 사용하지 않는다.

## M25 원점 점검 정책과 이식 한계

[결과와 실제 요청 표](M25.md) · [환경과 재현 방법](results/m25/reproduce.md) · [원장 요약](results/m25/decision.json). 환경 준비 후 `set -o pipefail`, `sha256sum --quiet -c bench/results/m25/SHA256SUMS`와 `python3 -B bench/m25_verify.py | cmp - bench/results/m25/decision.json`으로 검산한다. 아래 M24 검산기는 `f192ff0d7706dac16e0edde60a46f30a50730bd6`의 별도 복사본에서만 실행한다.

## M24 점검 전용 시한과 원본 이식

[판정](M24.md) · [재현](results/m24/reproduce.md) · [원장](results/m24/decision.json). 시험 환경 준비 후 `set -o pipefail`, `sha256sum --quiet -c bench/results/m24/SHA256SUMS`, `python3 -B bench/m24_verify.py | cmp - bench/results/m24/decision.json`을 실행한다. 아래 M23은 `fdafc356d9d4d50de1d50dee23e9946ac16a4e0c`의 별도 복사본에서 검산한다.

## M23 이식 검증

[결과](M23.md) · [검산과 복원](results/m23/reproduce.md) · [원본 46개 판정](results/m23/decision.json). `source scripts/env.sh`와 시험 환경을 준비하고 `set -o pipefail` 후 `python3 -B bench/m23_verify.py | cmp - bench/results/m23/decision.json`으로 확인한다. 아래 M22.5 검산은 `c0d61fb1491a01de53dab57d132568f612535583` 복사본을 사용한다.

## M22.5 Rust와 의존성 갱신

[결과](M22_5.md) · [입력과 재현](results/m22_5/reproduce.md) · [이전·현재 의존성](results/m22_5/deps/summary.json). 저장소 루트에서 `python3 -B bench/m22_5_verify.py | cmp - bench/results/m22_5/decision.json`을 실행한다. 새 부하가 발생하지 않는다. M22는 `301022dea0bb1b722b47b4a8121567cdee8a00d4`의 별도 복사본을 사용한다.

## M22 단기 지연 대조와 Caddy 호환성

[결과](M22.md) · [원본 및 재현](results/m22/reproduce.md) · [요청별 분해](results/m22/latency.svg) · [서비스 이식](../docs/migration.md). `python3 -B bench/m22_verify.py | cmp - bench/results/m22/decision.json`으로 새 부하 없이 확인한다. 아래 M21 검증은 B를 복원한 별도 복사본에서 진행한다.

## M21 로컬 장애와 회귀

[판정](M21.md) · [원본과 재현](results/m21/reproduce.md) · [오프라인 타임라인](results/m21/rehearsal.svg). M20과 같은 일반 설정으로 변경 전후를 비교했다. 고정 부하 지연 경보가 남아 있다. 새 부하 없이 저장소 루트에서 `python3 -B bench/m21_verify.py`로 검산한다. 테스트용 Python 의존성이 필요하다.

## M20 첫 성능 최적화 결산

[오프라인 HTML](M20.html) · [Markdown](M20.md) · [행별 CSV](results/m20/samples.csv) · [단계별 원본과 재현 명령](results/m20/reproduce.md) · [검증 기록](../docs/verification/m20-linux-x86_64.txt)

M19 일반 배포판과 Caddy·NGINX OSS·Traefik Proxy의 단기 비교다. PGO는 같은 블록에서 측정한 별도 배포판이다. H·F·S는 본 측정 8초씩 세 번, 확장 조건은 2초씩 두 번이다. 저장소 루트에서 다음 명령을 실행하면 서버를 기동하지 않고 원본, CSV, 요약과 두 보고서를 대조할 수 있다.

```bash
python3 -B bench/m20_audit.py --check
python3 -B bench/m20_present.py bench/results/m20/summary.json --output bench --check
```

[장시간 검증](../docs/m20-extended.md)은 별도 요청이 있어야 실행한다. 아래는 이전 측정과 당시 제품 상태다.

## M18 원점 연결과 공통 전송 경로

[설계·판정](M18.md) · [오프라인 검산](M18.md#저장본-검산) · [재현 명령](results/m18/reproduce.md) · [56개 구간](results/m18/samples.csv) · [검증 기록](../docs/verification/m18-linux-x86_64.txt)

현재 제품은 M18 X다. M16 채택본 A와 M17 실험 패치 B는 격리 복사본에서 복원한다. `python3 -B bench/m18_report.py bench/results/m18/follow.json`은 원본만 읽어 주·후속 수치 판정을 다시 계산한다. 이전 마일스톤의 제품 검산 명령은 해당 시점 소스에서 실행한다.

## M17 원점 연결과 스트리밍

[통합 후보와 판정](M17.md) · [저장본 검산](M17.md#저장본-검산) · [재현 명령](results/m17/reproduce.md) · [주·후속 40개 구간](results/m17/samples.csv) · [검증 기록](../docs/verification/m17-linux-x86_64.txt)

M16 B를 A로 사용했다. 동시성 128에서의 원점 접속과 CPU 감소에도 후속 동시성 32에서 두 차례 처리량 하락이 발생해 제품을 유지했다. `python3 -B bench/m17_report.py bench/results/m17/follow.json`으로 주 실험 통과와 최종 보류를 함께 검산한다.

## M16 리버스 프록시 통합 개선

[설계·측정·판정](M16.md) · [저장본 검산](M16.md#저장본-검산) · [새 측정](M16.md#새-측정) · [시료별 표](results/m16/samples.csv) · [검증 기록](../docs/verification/m16-linux-x86_64.txt)

성공당 CPU 기준으로 B를 채택했다. M16 당시 제품은 B이고 재현 시 별도 복제본의 통합 패치만 역적용해 A를 준비한다. 새 측정 없이 `python3 -B bench/m16_report.py bench/results/m16/follow.json`으로 주·후속 실험을 다시 계산할 수 있다. M10의 네 제품 비교는 과거 결과다.

## M15 현행 프록시의 성공당 CPU 비용

[분석과 판정](M15.md) · [저장본 검산](M15.md#저장본-검산) · [새 측정](M15.md#새-측정) · [시료별 표](results/m15/samples.csv) · [검증 기록](../docs/verification/m15-linux-x86_64.txt)

연결별 상대 IP 헤더 값 재사용은 할당을 줄였지만 성공당 CPU 기준에 미달했다. 현행 A를 유지한다. 아래 명령은 부하 없이 단계별 원본과 최종 판정을 확인한다.

```bash
(cd bench/results/m15 && sha256sum --quiet -c SHA256SUMS)
python3 -B bench/m15_report.py bench/results/m15/primary.json | cmp - bench/results/m15/primary-summary.json
```

## M14 원점 요청 한도 공유와 503 원인

[설계·결과](M14.md) · [부하 없는 검산](M14.md#저장본-검산) · [새 측정 절차](M14.md#새-측정) · [원본](results/m14/) · [검증 기록](../docs/verification/m14-linux-x86_64.txt)

로컬 한도 거절은 해소됐지만 G의 성능이 기준에 미달했다. 현행 A를 유지하고 구조 실험은 종료했다. 원인별 건수는 `cause.json`, 상세 계측을 끈 비교는 `score.json`으로 검산한다.

```bash
(cd bench/results/m14 && sha256sum -c SHA256SUMS)
python3 -B bench/m14_report.py bench/results/m14/cause.json
python3 -B bench/m14_report.py bench/results/m14/score.json
```

## M13 단일 포트에서의 실행 구조 비교

[설계·수치·재현](M13.md) · [원본](results/m13/) · [검증 기록](../docs/verification/m13-linux-x86_64.txt)

한 포트의 독립 런타임과 독립 프로세스는 모두 반복 A/A 기준에 미달했다. 아래 명령은 부하 없이 원본을 검증한다. L1은 중단 당시의 파일을 보존했고 L2-1에서 남은 계측을 확인했다. [새 측정](M13.md#새-측정)은 별도 출력 경로를 사용한다.

```bash
(cd bench/results/m13 && sha256sum -c SHA256SUMS)
python3 -B bench/m13_report.py bench/results/m13/follow.json
python3 -B -m unittest discover -s bench -p 'test_m1[23]*.py'
```

## M12 단일 프로세스의 독립 런타임

[판정과 재현 절차](M12.md) · [원본](results/m12/) · [빌드와 검증](../docs/verification/m12-linux-x86_64.txt)

제품과 분리한 임시 빌드에서 A·S·R·C를 비교했다. 아래 검산은 부하를 발생시키지 않는다. [새 측정](M12.md#새-측정)은 smoke → primary → follow 순으로 앞 단계의 원본을 검증하고 후속 실험을 하나만 선택한다.

```bash
(cd bench/results/m12 && sha256sum -c SHA256SUMS)
python3 -B bench/m12_report.py bench/results/m12/follow.json
python3 -B -m unittest discover -s bench -p 'test_m12*.py'
```

## M11 실행 워커 CPU 고정과 실행 구조

[판정·절차](M11.md) · [원본](results/m11/) · [빌드와 검증](../docs/verification/m11-linux-x86_64.txt)

아래 명령은 저장된 구간을 재검산한다. 새 실험은 [M11의 준비와 실행 절차](M11.md#재현과-중단-처리)를 따른다. M11의 4종 기준은 M10 L3에서 인용했다.

```bash
(cd bench/results/m11 && sha256sum -c SHA256SUMS)
for phase in smoke primary structure; do
    python3 -B bench/m11_summary.py "bench/results/m11/$phase.json"
done
```

## M10 HTTP/1.1 배치와 풀 분리

[판정과 재현 절차](M10.md) · [원본](results/m10/) · [빌드와 검증](../docs/verification/m10-linux-x86_64.txt)

프로세스 격리와 풀 분할을 서로 다른 L2에서 비교했다. 기본 제품과 튜닝한 NGINX의 h2 결과도 분리했다. 아래 검산은 부하를 발생시키지 않는다. 새 진단은 [M10 재현 절차](M10.md#재현-절차)를 따른다.

```bash
(cd bench/results/m10 && sha256sum -c SHA256SUMS)
for phase in primary pool h2; do
    python3 -B bench/m10_report.py "bench/results/m10/$phase.json"
done
python3 -B bench/report.py bench/results/m10/standard.json
```

## M9 CPU 진단과 마감 비교

[결과·재현 절차](M9.md) · [원본](results/m9/) · [작업 지시](../docs/Kubio_M9_Codex_Prompt.md)

제품 변경 후보 두 개를 각각 복원했다. 아래 명령은 저장된 자료만 읽고, A/A와 각 A/B의 순서·CPU 배치·입력을 대조한다. 새 실험은 [준비](#준비) 후 [M9 절차](M9.md#재현-절차)를 따른다. `m9.py`, `m9_h2.py`, `m9_peer.py`는 별도 진단이며 기존 4종 비교는 계속 `m8.py`로 실행한다. 진단용 패치는 제품 작업 트리에 적용하지 않는다.

```bash
(cd bench/results/m9 && sha256sum -c SHA256SUMS)
python3 -B bench/m9_pairs.py bench/results/m9/{controls-clean,trial}.json
python3 -B bench/m9_pairs.py bench/results/m9/{controls-clean,timer-trial}.json
python3 -B bench/m9_history.py bench/results/m9/standard.json
```

## M8 기본 비교

[결과와 원본](M8.md) · [시간 정책](../docs/Kubio_M8_Unified_Prompt.md) · [연기 목록](../docs/deferred-validation.md)

공통 리버스 프록시 비교는 Kubio, Caddy, NGINX Open Source, Traefik Proxy 순서에서 시작한다. 각 반복에서 시작 제품을 한 칸씩 옮긴다. 제품별 지원 기능은 따로 검증한다. 정식 보고서에는 네 제품의 상태와 제외 이유, 동일 조건의 원본과 명령을 남긴다. Kubio의 성능 변경은 같은 측정기로 이전 빌드와도 교차 비교한다.

### 준비

현재 CPU 배치는 Linux x86_64에서 0~5번이 서로 다른 물리 코어이고 8·9번이 2·3번의 SMT 형제인 장비 기준이다. 다른 배치라면 [실행기](m8.py)의 CPU 목록과 사전 점검을 조정하고 새 결과로 시작한다. Rust stable, Go 1.24 이상, Python 3.13, OpenSSL, taskset, curl, tar와 dpkg-deb가 필요하다. 고정 NGINX 패키지는 Ubuntu 26.04용이며 OpenSSL 3.5 이상이 필요하다. 기존 Caddy가 구버전이면 아래 준비 명령 전에 `CADDY`를 고정된 실행 파일로 지정한다. 별도 설치나 시스템 설정 변경 없이 제품을 임시 디렉터리에 준비한다.

```bash
source scripts/env.sh
export PYTHONDONTWRITEBYTECODE=1 CARGO_HOME="$KUBIO_WORK/cargo" UV_CACHE_DIR="$KUBIO_WORK/uv-cache"
uv venv --python 3.13 "$KUBIO_WORK/venv"
uv pip install --python "$KUBIO_WORK/venv/bin/python" -r tests/requirements.txt
source "$KUBIO_WORK/venv/bin/activate"
cargo build --release --locked
cargo build --release --locked --manifest-path bench/rust-origin/Cargo.toml --target-dir "$KUBIO_WORK/origin-target"
go build -o "$KUBIO_WORK/go-origin" bench/backend.go
go build -o "$KUBIO_WORK/load" bench/load.go
go test -c -o "$KUBIO_WORK/load.test" bench/load.go bench/load_test.go
python3 -B bench/products.py
out=$(mktemp -d "$KUBIO_WORK/m8.XXXXXXXX")
```

[고정 목록과 설정](products.py)에 공식 배포본과 실행 파일의 SHA-256, 출처, 제품별 설정 생성기가 있다. 첫 실행 때 임시 경로에 하루짜리 CA와 P-256 인증서를 만든다. 개인키와 실행 파일은 저장소에 넣지 않는다. 성능 시험 중 다른 빌드나 부하를 겹치지 않는다.

### 네 제품을 실행하고 보고서 만들기

```bash
python3 -B bench/m8.py --dry-run
python3 -B bench/m8.py --output "$out/quick.json"
python3 -B bench/report.py "$out/quick.json"
```

| 등급 | 전체 시간 | 실행 옵션과 용도 |
|---|---:|---|
| L1 | 30초 | `--profile smoke`로 기동, 공통 경로·오류, TLS 두 프로토콜과 종료 확인. `bench/smoke.sh harness --dry-run` 이후 `bench/smoke.sh harness`로 계측 도구 회귀 검사 |
| L2 기본 | 180초 | `--profile quick`으로 1초 예열, 5초씩 2회. `--servers kubio nginx --cases a1 rate --duration 3 --warmup 1 --repeat 2 --time-budget 90`처럼 일부 선택 가능 |
| L3 마감 | 600초 | `--profile standard`로 기본 `a1 rate h2`를 2초 예열, 8초씩 3회. 부하점은 `--rate 12000`처럼 지정. L3까지 Preliminary |
| L4 별도 요청 | 별도 계획 | `--profile extended`로 15초 이상 예열, 60초 이상, 5회 이상. [승인 후 사용할 명령](../docs/deferred-validation.md) |

- 각 명령은 먼저 같은 옵션의 `--dry-run`으로 조합과 예산을 확인한다. 실제 기동·직결·검증·예열·모든 조합과 종료를 합친 시간이다. 시간이 부족하면 낮은 우선순위의 조건을 연기한다. 빌드와 정적 분석은 분리한다.
- `--phase origins`는 Go·Rust 직결 1·2 CPU를 대조한다. 일반 실행은 `--backend rust --backend-cpus 2`가 기본이다. `--backend go` 또는 `--backend-cpus 1 2`로 대조한다. `--phase sample`은 프로파일 전용이고 `--phase trial`은 `$KUBIO_WORK/baseline`과 `$KUBIO`의 교차 실행이다. [링크 맵과 변경 복원](M8.md)을 참고한다.
- `a1`은 HTTP/1.1 동시 32, `rate`는 같은 경로의 고정 도착률, `h2`와 `tls-h1`은 TLS 1.3의 각 프로토콜, `big`은 단독 1 MiB 프록시다. 고정률 지연은 예정 시각부터 본문 검증까지다. 오류에 타임아웃을 다시 더하지 않는다. 1 KiB의 p99 ≤ 10 ms, 오류와 누락 합계 ≤ 예정량의 0.1%를 반복마다 표시한다. 보고서의 P는 통과, F는 실패다.
- 원본을 덮어쓰지 않는다. 중단되면 동일 셸·출력 경로에서 같은 명령에 `--resume`을 추가한다. 남은 시간과 기존 순서를 검사하고 장비, 빌드, 프로파일, 설정 템플릿, 인증서, 발생기, 원점과 입력이 일치할 때만 완료된 행을 재사용한다. 중단된 행은 별도 보관한다. L4와 과거 장시간 시험은 명시적 요청 없이는 실행하지 않는다. 기존 `--formal`, `--continuous`에도 `--profile extended`가 필요하다.
- [계측 범위](load.md)에 따라 cgroup 메모리, PSS, RSS를 별도 열로 읽는다. 전용 cgroup이 없으면 프로세스 트리 표본을 쓴다. 교체된 worker와 표본 사이의 피크를 놓칠 수 있다. 같은 프로세스가 공유한 메모리는 RSS 합계에서 여러 번 집계될 수 있다.

## 과거 2종 재현 경로

측정 대상은 자체 루프백 서버 두 개다. 서버 프로세스는 차례로 실행한다. [비교 설정](Caddyfile)과 [Kubio 설정](kubio.toml.in)은 루프백 포트와 같은 [테스트 원점](backend.go)을 사용한다. [실행 스크립트](run.py)는 별도 임시 디렉터리에 동일한 바이트열로 1 KiB와 1 MiB 파일을 만들고 측정 종료 시 서버와 데이터를 정리한다.

## M7 후속 측정

[지속 처리량·연결·TLS](M7.md)에 정식 도착률과 30분 HTTPS 시험을 별도로 기록했다. 아래 최대 처리량과 기존 단기 결과는 당시 바이너리의 기준점이다. 현재 실행기는 `--rates`에 명시한 모든 단계를 수행하고 통과한 최고 단계 중 낮은 쪽의 80%를 추가한다. 지정하지 않으면 5,000부터 160,000까지 2배씩 늘린다. `--scheduled-only`는 직결 원점을 유지하고 두 서버의 최대 처리량 시험을 생략한다. 각 시료의 서버 프로세스를 새로 시작한다. 중단된 결과에만 동일 조건으로 `--resume`을 사용한다.

## 재현

Linux x86_64, Rust stable, Go 1.24 이상, Python 3, taskset이 필요하다. 이 환경은 Rust 1.98.0, Go 1.26.8, Python 3.13, Ryzen 5 7600, FD 소프트 한도 4096을 사용했다. [Caddy v2.11.9 공식 배포판](https://github.com/caddyserver/caddy/releases/tag/v2.11.9)을 설치하지 않고 임시 작업 경로에서 검증할 수 있다. 저장소 루트에서 실행한다.

```bash
source scripts/env.sh
cargo build --release --locked
(
  set -eu
  cd "$KUBIO_WORK"
  curl -fLsS -o caddy.tgz https://github.com/caddyserver/caddy/releases/download/v2.11.9/caddy_2.11.9_linux_amd64.tar.gz
  echo '5b8cb7faf8726a2028ad96a66e54e6e81e8f361bc6175e5d22bbd997cc5177fb  caddy.tgz' | sha256sum -c -
  tar -xzf caddy.tgz caddy
)
export CADDY="$KUBIO_WORK/caddy"
python3 bench/run.py --sweep --output "$KUBIO_WORK/quick.json"
python3 bench/report.py "$KUBIO_WORK/quick.json"
```

기존 결과를 덮어쓰지 않도록 매번 새 출력 파일을 사용한다. `--sweep`을 빼면 동시성 32의 최대 처리량 시험만 수행한다. `--cases static proxy`처럼 항목을 선택할 수 있다. 기존 정식 측정은 기본 세 항목을 모두 사용했다. 아래 정식 명령은 안정성 마일스톤에서 사용한다.

```bash
python3 bench/run.py --profile extended --formal --output "$KUBIO_WORK/formal.json"
python3 bench/report.py "$KUBIO_WORK/formal.json"
```

도착률별 지속 시험은 `--profile extended --formal --sweep`으로 별도 실행한다. 다른 부하 실험과 동시에 실행하지 않는다. [발생기 옵션과 집계 규칙](load.md), [연결과 TLS](connections.md), [느린 수신자 혼합 부하](mixed.md), [압축·로그·재로드](operations.md)의 명령도 같은 환경에서 실행한다.

## 비교 기준

- 공식 바이너리 SHA-256은 `a563843e11cbce39c557bd429ebb787d56f49d51d9bbb3292cd9b36b37a60cdf`다. 배포본과 이 환경의 `/usr/bin/caddy`가 일치했다. 각 JSON에는 당시의 Kubio 실행 파일 해시와 크기도 있다. 개발 중 빌드가 달라진 비교는 해당 파일의 해시 기준으로 해석한다.
- 측정 전에 9개 요청의 상태 코드와 본문 길이·SHA-256을 대조한다. 성공 응답의 Content-Type, Content-Length, Content-Encoding, Content-Range, Accept-Ranges를 비교한다. 404는 표현이 없으므로 상태와 본문만 대조한다. Date, Server, Via, 파일시각, 구현마다 다른 ETag 문자열은 비교에서 제외한다. ETag 조건 동작은 별도 통합 테스트에서 확인한다.
- 주 실험에서는 TLS·압축·접근 로그를 끄고 HTTP/1.1 keep-alive로 같은 내용의 응답을 받는다. 모든 응답에서 상태, Content-Type, 본문 해시를 확인한다. 오류·타임아웃·불일치는 성공 처리량에서 제외한다. 원점은 CPU 5, 부하 발생기는 CPU 2~4, 서버는 CPU 0~1로 고정했다. 100ms마다 서버 RSS를 표본 검사해 256 MiB를 넘으면 중단한다. 이는 실험 중단 기준이며 커널의 메모리 강제 제한과는 차이가 있다.
- 동시 요청 최대 32, 각 요청 시한 3초, 시험별 상한은 예열과 측정 시간의 합에 10초를 더한 값이다. 전송 오류가 전체 건수의 5%를 넘는 시료 또는 성공이 없는 시료는 중단한다. 코드는 예정 도착 수를 분모로 사용하므로 누락이 많은 실행은 원본에서 누락도 함께 확인한다. 성공 RPS는 배출 시간까지 포함한다.
- `rows`는 각 반복의 원본이다. `summary_min_median_max`의 세 숫자는 최솟값·중앙값·최댓값 순이다. CPU 시간은 /proc의 user+system tick 차이를 100으로 나누며, 성공당 비용에는 실패한 요청이 사용한 서버 CPU도 포함한다. 예열 후 파일 캐시를 유지한다. 시작 시간은 실행부터 첫 검증 응답까지다.
- [일정 도착률 시험에서의 지연 누락 문제](https://github.com/giltene/wrk2)를 고려해 예정된 전송 시각부터 응답 검증까지를 측정한다. 마감까지 보내지 못한 요청은 missed로 기록한다. 측정 시간이 짧을수록 타이머와 운영체제 스케줄링에 민감하다. 전용 장비가 아니며 원점과 발생기도 같은 호스트를 사용한다.

## 정식 HTTP/1.1 처리량 비교

[실행별 원본과 최솟값·중앙값·최댓값](results/formal.json)을 `python3 bench/report.py bench/results/formal.json`으로 검증해 산출했다. 2026-12-14 KST, 각 조건의 예열 15초와 측정 60초, 서버마다 5회 교차 반복이다. 같은 빌드와 비교 설정을 사용하고 반복마다 서버 실행 순서를 바꿨다. 1 KiB 정적 파일과 프록시, 2바이트 고정 응답을 서로 다른 구간에서 측정했다. 직결 한 구간과 서버 비교 30구간이 있으며, 서버 비교에서 상태·헤더·본문 해시를 통과한 응답은 총 158,320,522건이다.

| 구분 | 서버 | 성공 RPS 중앙값 (범위) | p50 / p95 / p99 ms | CPU µs/성공 | 최고 RSS KiB¹ | 오류 / 누락 합계 |
|---|---|---:|---:|---:|---:|---:|
| 고정 | kubio | 198,626 (195,243~199,621) | 0.130 / 0.362 / 0.639 | 8.26 | 8,944 | 0 / 0 |
| 고정 | caddy | 90,582 (89,372~91,450) | 0.243 / 0.922 / 2.490 | 17.25 | 60,476 | 0 / 0 |
| 정적 | kubio | 78,621 (78,326~79,499) | 0.381 / 0.676 / 1.040 | 23.13 | 17,816 | 0 / 0 |
| 정적 | caddy | 39,981 (39,809~40,220) | 0.610 / 2.097 / 4.424 | 43.30 | 59,280 | 0 / 0 |
| 프록시 | kubio | 84,400 (83,382~85,569) | 0.365 / 0.643 / 0.926 | 21.01 | 16,728 | 0 / 0 |
| 프록시 | caddy | 36,035 (35,444~36,401) | 0.672 / 2.343 / 4.456 | 47.48 | 61,280 | 0 / 0 |

¹ 실행별 100ms 간격 RSS 관측 최댓값의 중앙값이다.

직결 백엔드는 95,163 RPS, p99 0.811ms였고 CPU 한 개에서 60초 중 59.09초를 사용했다. Kubio의 고정 응답 실험에서 부하 발생기는 CPU 세 개의 합산 180초 중 중앙값 156.43초를 사용했다. 이 결과는 지정한 동시성 및 장비의 종단 간 성능이다. 일정 도착률의 안정 처리량이나 TLS 처리량을 나타내지 않는다. 닫힌 루프에서는 별도 예정 요청이 없어 누락은 항상 0이다.

## 개발 중 빠른 비교

[기본 기능 빌드의 원본](results/quick.json)은 예열 0.5초, 측정 1초, 두 번 교차했다. 아래는 동시성 32의 결과다. 도착률을 고정한 실험은 따로 제시한다.

| 구분 | 서버 | 성공 RPS 중앙값 (범위) | p50 / p95 / p99 ms | CPU µs/성공 | 최고 RSS KiB¹ | 오류 / 누락 합계 |
|---|---|---:|---:|---:|---:|---:|
| 고정 | kubio | 183,575 (177,102~190,048) | 0.143 / 0.374 / 0.674 | 8.70 | 9,154 | 0 / 0 |
| 고정 | caddy | 93,397 (92,911~93,883) | 0.243 / 0.887 / 2.138 | 17.05 | 56,602 | 0 / 0 |
| 정적 | kubio | 80,273 (79,749~80,798) | 0.379 / 0.643 / 0.911 | 22.92 | 12,746 | 0 / 0 |
| 정적 | caddy | 41,085 (40,157~42,014) | 0.604 / 2.023 / 4.088 | 43.19 | 56,668 | 0 / 0 |
| 프록시 | kubio | 85,396 (84,190~86,602) | 0.367 / 0.647 / 0.881 | 20.95 | 14,636 | 0 / 0 |
| 프록시 | caddy | 30,370 (26,269~34,472) | 0.772 / 3.236 / 5.652 | 49.64 | 57,584 | 0 / 0 |

¹ 실행별 100ms 간격 RSS 관측 최댓값의 중앙값이다.

동일 호스트의 원점 직결은 98,181 RPS, 서버 CPU 0.99초/초였다. 프록시 결과는 원점 코어의 한계에 가깝다. 고정 응답에서 Kubio 부하 발생기 CPU는 평균 2.45초/초였다. 위 수치를 서버 자체의 절대 최대 용량으로 일반화할 수 없다.

### 일정 도착률과 같은 부하에서의 비교

5천, 1만, 2만, 4만, 8만 건/초 순으로 올렸다. 모든 반복에서 p99 ≤ 10ms이고 오류와 누락 합계가 예정 건수의 0.1% 이하여야 통과다. 아래 최고치는 1초씩 두 번 통과한 이산 단계다. 특히 프록시는 낮은 단계에서도 한 차례씩 기준을 벗어났다. 장기 안정 처리량은 이 표로 정할 수 없다.

| 1 KiB 대상 | Kubio 최고 통과 단계 (실제 RPS 중앙값) | Caddy 최고 통과 단계 (실제 RPS 중앙값) | 낮은 단계의 80% | 해당 부하 p99 ms Kubio / Caddy | 서버 CPU µs/성공 Kubio / Caddy | 최고 RSS KiB 중앙값 Kubio / Caddy |
|---|---:|---:|---:|---:|---:|---:|
| 정적 파일 | 40,000 (39,995) | 20,000 (19,997) | 16,000 | 1.36 / 3.37 | 30.0 / 64.1 | 10,174 / 55,554 |
| 프록시 | 40,000 (39,993) | 5,000 (4,995) | 4,000 | 1.29 / 1.34 | 32.5 / 73.8 | 9,234 / 51,946 |

두 서버 모두 전송 오류는 없었다. 정적 파일 8만 단계에서 Kubio 누락은 4,584·2,521건, Caddy는 45,663·39,159건이었다. 프록시 8만 단계의 Kubio 첫 p99는 10.09ms로 기준을 넘었다. Caddy의 프록시 1만 단계도 첫 p99가 11.93ms였다. 예정 시각과 실제 전송 시각을 구분하지 않는 최대 처리량 표와 직접 대조하지 않는다.

## 비용 분석과 수정

1. [최초 경량 빌드](results/baseline.json)에서 정적 파일의 처리량이 고정 응답에 비해 낮았다. `python3 bench/profile.py`로 500개 요청을 추적했다. 작은 파일 조회와 읽기를 따로 넘길 때 [futex 6,020회](results/syscalls-before.txt), 조건 없는 16 KiB 이하 파일만 한 작업으로 처리한 후 [3,208회](results/syscalls-after.txt)였다. 같은 단기 조건과 경량 빌드의 [수정 후 결과](results/optimization.json)에서 정적 파일 RPS 중앙값은 48,138에서 76,418로, p99는 1.55ms에서 0.89ms로 바뀌었다. 범위·조건부 응답과 큰 전송의 경로는 유지했다.
2. [gzip 비용](results/operations.json)이 높아 `python3 bench/profile.py --gzip`으로 작업 전환을 조사했다. 본문의 마지막 데이터 프레임이 확실할 때 같은 작업에서 코덱 종료를 처리했다. 500건의 futex 호출이 [5,533회](results/gzip-before.txt)에서 [3,098회](results/gzip-after.txt)로 줄었다. [다시 측정한 결과](results/operations-optimized.json)에서 gzip만 켰을 때 성공당 CPU는 Kubio 49µs, Caddy 38µs였다. 처음에는 각각 101µs와 36µs였다. 프레임을 넘기는 횟수는 줄었지만 gzip의 CPU 비용은 여전히 높았다. 두 개발 빌드 사이에는 운영 제어와 연결 관리 보완도 포함한다.
3. [새 TLS 연결](connections.md)은 기본 그룹에서 Caddy가 더 빨랐다. 클라이언트 그룹을 고정한 추가 진단에서 순서가 달라졌지만 서버 암호 정책은 그대로 유지했다. [혼합 실험](mixed.md)에서는 대용량 정적 전송이 소폭 낮았고 발생기 코어도 포화에 가까웠다. 새 발생기에서 재현하기 전까지 파일 경로를 추가로 변경하지 않는다.
