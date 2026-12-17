# M36 원장 검산과 격리 재현

[판정과 근거](../../M36.md) · [오프라인 HTML](../../M36.html) · [고정한 빌드와 조건](build.json) · [후보 패치](candidate.patch) · [판정 JSON](decision.json) · [성능 시료](samples.csv) · [M35 입력의 출처](../m35/reproduce.md)

## 저장된 결과만 확인하기

**이 절차는 서버를 기동하지 않는다.** Linux x86_64, Bash, Git, GNU coreutils와 Python 3.13을 사용한다. M36 기록 커밋의 저장소 루트에서 시작한다. 후속 작업이 있으면 `rev`에 해당 기록 커밋을 지정한다. 시험 의존성이 설치된 환경에서는 가상환경 생성·설치·활성화 세 줄을 건너뛸 수 있다. 패키지 설치에는 로컬 캐시 또는 패키지 저장소가 필요하다. 이후 검산은 오프라인으로 동작한다.

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN M21_ORIGIN M22_LEDGER M35_ORIGIN M35_LOAD M36_CHECK_TREE
unset PYTHONOPTIMIZE PYTHONPATH SSLKEYLOGFILE RUSTFLAGS CARGO_ENCODED_RUSTFLAGS
unset CARGO_BUILD_TARGET CARGO_BUILD_RUSTFLAGS CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS
unset RUSTC_WRAPPER RUSTC_WORKSPACE_WRAPPER
source scripts/env.sh
w=$KUBIO_WORK
export PYTHONDONTWRITEBYTECODE=1 UV_CACHE_DIR="$w/uv" RUFF_CACHE_DIR="$w/ruff"
rev=$(git rev-parse HEAD)
mkdir "$w/audit"
git archive "$rev" | tar -xf - -C "$w/audit"
uv venv --python 3.13 "$w/py"
uv pip install --python "$w/py/bin/python" -r "$w/audit/tests/m23-requirements.txt" ruff==0.17.7
source "$w/py/bin/activate"
(
    cd "$w/audit"
    d=bench/results/m36
    sha256sum --quiet -c "$d/SHA256SUMS"
    python3 -B bench/m36_verify.py | cmp - "$d/decision.json"
    python3 -B bench/m36_present.py --check
)
```

[통합 검산기](../../m36_verify.py)는 과거 X/K 시료와 M36 새 측정을 분리한다. M36의 실제 순서, 입력과 바이너리 해시, 표본별 프로세스·시각·단위, 원점 영수증, 설정 세대, 전송과 회수 결과를 읽고 짝별 절감량과 중단·보류 조건을 다시 계산한다. 임시 복사본에만 패치를 적용하거나 역적용해 판정에 맞는 제품과 반대편 빌드의 입력 해시를 확인한다. 운영 설정과 실행 파일은 필요 없다. 데이터가 맞지 않으면 기록 커밋과 소스 해시부터 대조한다. 기존 체크섬이나 판정 파일은 재생성하지 않는다.

## 새 단기 시험을 위한 준비

아래부터는 별도로 허용된 새 M36 실험에서만 사용한다. 이전 측정을 재개하지 않는다. 같은 셸에서 M36 기록 커밋의 Git 저장소 루트로 돌아와 있다. `$w`는 `scripts/env.sh`가 디스크 기반 `TMPDIR` 아래 새로 만든 디렉터리다. 출력은 `$w/results`에 쓰며 이전 원장과 합치지 않는다.

- [빌드 정보](build.json)의 환경은 Rust 1.100.1·LLVM 23.1.5, Python 3.13.14, Go 1.26.8, OpenSSL 3.5.5다. rustfmt·Clippy, C/C++ 컴파일러, CMake, Go 도구, curl, zstd, Bubblewrap과 사용자 네트워크 네임스페이스가 필요하다. HTML 브라우저 검사에만 추가로 Playwright 1.66.0과 브라우저를 쓴다.
- 물리 코어 6개와 발생기용 SMT 짝 두 개, `taskset`, systemd 사용자 스코프, cgroup v2 메모리·CPU 통계, 같은 사용자가 읽을 수 있는 `/proc/<pid>/smaps_rollup`과 `smaps`가 필요하다. 실제 배치는 [성능 계획](perf.plan.json)에 담긴다. 전용 코어를 확보할 수 없으면 결과를 원래 채점과 동등하게 취급하지 않는다.
- Rust 사용자 설정의 CPU 전용 옵션·PGO·릴리스 프로필 덮어쓰기를 배제한다. 빌드와 시험은 순차 실행한다. 다른 부하와 프로파일러도 겹치지 않게 한다. `TMPDIR` 및 작업 디렉터리는 개인 소유의 실제 경로를 사용한다.

[빌드 스크립트](../../m36_build.sh)는 명시한 단계 하나만 수행한다. `sources`는 M35 기록 `59c9e2f7168e0210aaf2cb3be0132d14ba29216a`를 별도 디렉터리에 풀고 아래 검사를 끝낸 뒤에만 비교용 아카이브를 준비한다.

```bash
out="$w/results"
bash bench/m36_build.sh sources
```

```bash
# sources 안에서 실행되는 선행 검산이다. 수동 확인이 필요할 때만 반복한다.
(
    cd "$w/M35"
    sha256sum --quiet -c bench/results/m35/SHA256SUMS
    python3 -B bench/m35_verify.py | cmp - bench/results/m35/decision.json
    python3 -B bench/m35_features.py --check
    python3 -B bench/m35_present.py --check
)
```

|입력|복원 기준|역할|
|---|---|---|
|X|`c0d61fb1491a01de53dab57d132568f612535583`|누적 변화 진단 전용|
|M31·M32·M33|[버전별 커밋](../../m36_bridge.py)|증가 시점 확인 전용|
|K|`14793b836ff8036c233762d366525988ef97bb4a`|M35와 제품 입력이 같은 기준판|
|B|K의 새 아카이브에 `candidate.patch` 적용|기본 기능·HTTP/3 포함 최종 후보|
|lean|B와 같은 소스·잠금 파일, `--no-default-features`|HTTP/3 제외 회귀 전용|

빌드에는 각 아카이브의 잠금 파일과 `--locked --offline`을 사용한다. 캐시가 비었을 때만 아래 준비 명령으로 잠금 파일에 맞는 의존성을 먼저 받는다. 원점은 M35의 독립 Rust 패키지에 M17·M19·M20 계측 패치를 순서대로 적용한 복사본이다.

```bash
# 캐시 준비가 필요한 경우에만 실행
for arm in X K M31 M32 M33 origin; do
    (cd "$w/$arm" && cargo fetch --locked)
done
```

```bash
bash bench/m36_build.sh baseline
```

이 단계에서 X와 K를 각각 `$w/<판>/target/release/kubio`로 빌드한다. [기존 발생기 빌드](../../build_m22tools.sh)는 합성 요청 도구와 Go 테스트를 별도 경로에서 준비한다. 계측 원점은 `$w/origin20-target/release/rust-origin`, 발생기는 `$w/m22load`, 일회용 인증서 묶음은 `$w/m8-certs`다. 제품 X·K·B·lean과 중간판은 Rust 1.100.1이다. 독립 계측 원점만 M35와 동일한 SHA-256이다. 원점 빌드 디렉터리에서 사용한 기본 stable은 Rust 1.98.0이었고 ELF의 .comment로 확인했다. 재현 스크립트에서는 이 원점 임시 복사본에만 1.98.0을 명시한다. 사전에 rustup의 1.98.0 도구 체인도 준비한다. 시험에 과거 dist 파일을 사용하지 않는다. 경로와 도구가 달라지면 실행 파일 해시도 달라질 수 있다.

## 진단부터 채점까지

**다음 `m36_run.py` 명령은 직접 띄운 로컬 프로세스에 요청을 보낸다.** [실행기](../../m36_run.py)가 호출마다 같은 인자로 `--dry-run`을 먼저 수행하고 성공할 때만 본 실행을 시작한다. 모든 명령에 같은 `$out`을 쓴다. 실패하면 해당 지점에서 멈춘다. 새 원장을 만들면서 시간 예산을 초기화하지 않는다.

```bash
python3 -B bench/m36_run.py diag "$out"
```

[초기 진단](diag.plan.json)이 끝나면 프로세스 정리를 확인한다. 연결 수·경로 수·풀 수·전송 방식별 차이와 매핑을 검토한 뒤에 후보를 빌드한다. `candidate`는 새 K 복사본 두 개에 같은 패치를 적용하고 fmt, Clippy, 바이너리 단위 시험, 통합 실행 파일 준비, 일반 release 빌드를 수행한다. 중간판 세 개만 의존성 출력을 공유하며 제품 패키지는 다시 빌드한다. 이후 `contract`에서 기본·기본 기능 제외 통합 시험은 각각 별도 debug 빌드로, 전송과 Python 서비스 회귀는 일반 release로 실행한다. 제외판 release 빌드 성공과 통합 시험의 통과 근거를 구분한다.

```bash
bash bench/m36_build.sh candidate
bash bench/m36_build.sh freeze
```

[고정 절차](../../m36_freeze.py)는 M35 아카이브에서 제품 입력과 K의 동일성을 확인하고 `$out/build.json`에 진단·후보·소스·바이너리 해시와 채택 기준을 저장한다. 현재 체크아웃이 이미 B여도 후보를 중복 적용하지 않는다. 주 지표는 HTTP 풀 64개를 모두 사용하고 하위 연결 1개와 원점 유휴 연결 64개를 유지한 상태의 전체 PSS다. 마지막 응답 40ms 뒤부터 20ms 간격 세 표본의 중앙값을 쓴다. 상태 조회는 채점 뒤에 한다. 주 지표는 이후 측정 결과에 따라 바꾸지 않는다.

```bash
python3 -B bench/m36_run.py bridge "$out"
python3 -B bench/m36_run.py contract "$out"
python3 -B bench/m36_run.py life "$out"
python3 -B bench/m36_run.py pools "$out"
```

|단계|준비·정리 포함 상한|관측 범위|
|---|---:|---|
|`diag`|32초|X/K, 정지점별 매핑과 연결·풀 수|
|`bridge`|15초|예비 16초 중 중간판 진단에 배정|
|`contract`|36초|첫 사용, 서로 다른 CA, 재로드·취소, 회귀 9종|
|`life`|46초|보호 기능별 대조, K와 B 각각 주문 19계약과 24회 반복 회수|
|`pools`|26초|1·16·64개 풀마다 KK·KB·BK·BK·KB|
|`perf`|169초|L2 주 실행 1회, 내부 실행기 165초|
|`cold`|10초|`contract`가 성공하고 36초 안의 잔여 시간이 충분할 때만 사용|
|`fixed`|29초|`perf`가 성공하고 169초 안에서 29초 이상 남았을 때만 사용|

### 명시적 부하 단계

```bash
python3 -B bench/m36_run.py perf "$out"
```

[부하 원장](perf.json)의 32구간은 F·W의 K/K 네 구간, F·W·H에서 KB·BK·BK·KB 순서의 24구간, H·W의 X/K 보조 네 구간이다. 각 구간은 예열 1초와 채점 3초다. F는 연결 32개와 36,000개 예약, W와 H는 각각 동시성 128과 32의 폐쇄형이다. X/K 표본은 K/B 판정에서 제외한다. `perf-NN.bin.gz`의 번호는 1부터 센 실행 순서다. E, D, R은 같은 예약별로 검산한다. 서로 다른 시각의 메모리 최고치를 더하지 않는다.

### 첫 사용 보조 진단

원래 시험에서 첫 WSS 지연이 네 쌍 모두 증가해 새 서버에서 확인한 절차다. `perf` 종료 후 진행한다. [보조 계획](cold.plan.json)은 16개 K/B 쌍과 K/K 8쌍이다. 이 48회는 첫 사용 계약을 반복한 별도 원장이다. 본계약 분모에 더하지 않는다.

```bash
python3 -B bench/m36_run.py cold "$out"
```

### 선택 진단으로 고정 부하 X/K 확인하기

`cold` 뒤에 `perf`의 남은 시간을 확인한다. 준비·종료를 포함한 `perf` 실측이 140초 이하여서 L2 배정 169초 중 29초 이상 남았을 때만 다음 명령을 따로 실행한다. [실행기](../../m36_run.py)가 조건과 잔여 총량을 다시 검사한다.

```bash
python3 -B bench/m36_run.py fixed "$out"
```

`perf`의 X/K 보조 구간에 빠진 F를 XK·KX 두 쌍으로 관측한다. 이 네 구간도 각 1초 예열·3초 채점이며 기본판 K와 후보 B의 회귀 판정에서는 제외한다. 시간이 모자라면 미실행으로 남긴다.

상한 총 330초 중 내부 합계는 325초 이하다. 외부 여유 5초를 남긴다. `cold`는 `contract` 잔여 시간을 쓰고 `bridge`는 예비 시간을 쓴다. L2의 `perf`와 `fixed`를 합친 시간은 169초 이하로 제한해 전체 L2 상한 180초를 지킨다. 모든 시도는 `*.wall.json`에 남는다. 설치·빌드·정적 검사·단위 시험·오프라인 검산 시간은 이 합계에서 분리한다.

## 새 원장 검산과 정리

```bash
python3 -B bench/m36_perf_verify.py "$out" --csv > "$w/performance.json"
python3 -B bench/m36_life.py "$out/life.json" --audit
PYTHONPATH="$PWD/bench" python3 -B - "$out" <<'PY'
import json, os, sys
from pathlib import Path
from m36_verify import verify
out = Path(sys.argv[1])
if os.environ.get("M36_CHECK_TREE"):
    os.chdir(os.environ["M36_CHECK_TREE"])
result = verify(out, export=True)
with (out / "decision.json").open("x") as f:
    print(json.dumps(result, sort_keys=True, ensure_ascii=False, indent=2, allow_nan=False), file=f)
print(result["decision"], result["product"])
PY
```

export=True는 새 원장에 정지점(checkpoints.csv)과 별도 F(fixed.csv)를 추가한다. 이미 있는 CSV는 덮어쓰지 않고 대조한다. 새 측정에서는 실행 시각·PID·포트·측정값이 달라진다. 새 판정을 과거 JSON과 바이트 단위로 비교하지 않는다. 통합 검산기는 실행한 단계와 채택할 제품 소스까지 대조한다. 새 판정이 저장 당시와 달라 `working product differs`가 발생하면 원본 작업 트리는 그대로 두고 해당 판정의 제품 아카이브를 사용한다. 새 판정이 보류·기각이라면 위 Python 블록 앞에 `export M36_CHECK_TREE="$w/K"`를 추가한다. 채택이면 `"$w/B"`를 지정한다. 나머지 검산 실패는 그대로 보존한다.

첫 실패에서 시도 원본, 단계별 계획, 시간 원장을 함께 보존한다. 완료하지 못한 단계는 미실행 또는 실패로 구별한다. `active=true`인 원장은 중단 원인을 확인하고 직접 기동한 자식과 스코프만 정리한다. 기존 성공 구간이나 L2는 반복하지 않는다. 이 기록의 완주 형식은 여덟 단계 각 1회다. 결측·실패 원장을 지우거나 성공본과 합치지 않는다.

보존할 자료는 소스·입력 해시, 합성 시험 결과와 비식별 원장이다. 브라우저·프로세스 로그, 메모리 덤프, 인증서·키, 계정·세션·실행 파일은 제외한다. 필요한 결과를 검토하고 별도 보관한 뒤 가상환경을 종료하고 직접 만든 `$w`만 정리한다. 외부 장비 시험과 운영 전환은 [별도 절차](../../../docs/m35-hosts.md)로 남는다.
