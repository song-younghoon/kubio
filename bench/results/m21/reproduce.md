# M21 재현과 판정

[결과](../../M21.md) · [개발 지침](../../../docs/Kubio_M21_Codex_Prompt.md) · [운영 절차](../../../docs/operations.md) · [검증 기록](../../../docs/verification/m21-linux-x86_64.txt)

## 원본만 검산

저장소 루트에서 실행한다. Python 3.13과 [테스트 의존성](../../../tests/requirements.txt)이 필요하다. 서버, 원점, 실행 중인 벤치마크와 비밀 키는 필요 없다. 이번 장비의 Git 추적 제외 경로인 dist/m21/kubio-A와 dist/m21/kubio-B에는 실제 채점 파일을 별도로 보존했다. 운영 배포 대상에서는 제외한다. `--release PATH`를 추가하면 이번에 채점한 B 실행 파일인지도 확인한다. 재빌드한 바이너리는 환경과 절대 경로에 따라 다를 수 있다.

```bash
set -euo pipefail
r="$PWD/bench/results/m21"
sha256sum -c "$r/SHA256SUMS" --quiet
sha256sum -c bench/results/m20/SHA256SUMS --quiet
python3 -B bench/m20_audit.py --check
python3 -B bench/m20_present.py bench/results/m20/summary.json --output bench --check
python3 -B bench/m21_verify.py | cmp - "$r/decision.json"
python3 -B tests/m21_timeline.py "$r/rehearsal.json" | cmp - "$r/rehearsal.svg"
```

`HEAD`와 `start.txt`는 미커밋·미추적 작업을 포함한 시작점이다. `initial.sha256`은 그때의 파일 목록이다. 제품 A는 HEAD보다 앞선 로컬 M18 제품이며 M19의 기존 파일은 보존했다. `product.patch`는 제품 A→B, `handbook.patch`는 시작 때 이미 존재한 문서와 테스트의 변화다. B에서 A를 복원할 때는 임시 복사본에서만 역적용한다. 저장된 제품 소스 전체의 해시와 각 시험의 dry-run, 구간별 원본·종료 확인, 실행 도구와 패치 해시를 함께 보관한다. `build/`는 초기 컴파일 오류와 보완 후 검사까지 포함한다. 루트의 새 B로 M19의 제품 일치 검사를 직접 돌리면 소스가 달라졌으므로 실패한다.

## 새 로컬 시험 준비

캠페인을 새로 수행할 때만 사용한다. 동일한 머신과 빌드 옵션에서 비교하고 깨끗한 임시 작업 폴더를 사용한다. 빈 결과 폴더를 만든다. 루트에서 기존 소스를 지우거나 이전 결과를 덮어쓰지 않는다. HTTP/2 가능한 curl, OpenSSL, Git, GNU time, Rust stable, Go, Caddy, Python 3.13이 필요하다. 디스크 기반 TMPDIR 아래에 빌드하고 사전 준비한 의존성만 사용하는 격리 환경도 가능하다.

```bash
set -euo pipefail
unset KUBIO_WORK
source scripts/env.sh
w="$KUBIO_WORK"
r="$PWD/bench/results/m21"
out=$(mktemp -d "$w/new.XXXXXXXX")
export CARGO_HOME="$w/cargo" PYTHONDONTWRITEBYTECODE=1
export CADDY=$(command -v caddy)
python3 -m venv "$w/venv"
source "$w/venv/bin/activate"
python3 -m pip install --no-cache-dir -r tests/requirements.txt ruff==0.17.7
mkdir "$w/product"
cp -r src Cargo.toml Cargo.lock "$w/product/"
(
  cd "$w/product"
  git apply --no-index --reverse "$r/product.patch"
  sha256sum -c "$r/A.sha256" --quiet
  cargo build --release --locked
  cp "$KUBIO" "$w/kubio-A"
)
bash bench/build_m20tools.sh
cp -r bench/rust-origin "$w/m21-origin"
(
  cd "$w/m21-origin"
  git apply --no-index "$OLDPWD/tests/m21_origin.patch"
  export CARGO_TARGET_DIR="$w/m21-origin-target"
  cargo fmt -- --check
  cargo build --locked --release
  cargo clippy --locked --all-targets -- -D warnings
)
PYTHONPATH=bench python3 -B - <<'PY'
from m8 import openssl, work
p = work() / "m8-certs"
p.mkdir(mode=0o700)
openssl(p)
PY
```

실제 캠페인은 제품 파일을 편집하기 전에 A를 빌드해 원래 테스트로 검사했다. 재현 시 A의 접근 로그에는 요청 이벤트만 있어 현재 테스트의 요청 ID 필터도 같은 의미다. 차이를 완전히 복원하려면 시험용 복사본의 `tests/reload.py`에 `handbook.patch`의 해당 파일 부분만 역적용한다. 배포 파일까지 확인하려면 M19 배포본과 결과가 있는 임시 저장소에서 A 복원 후 `python3 -B bench/verify_m19.py --bundle dist/m19 | cmp - bench/results/m19/decision.json`을 사용한다.

## L1과 장애 L2

실행 중인 시험이 없을 때만 진행한다. L1A는 세 검사 성공, L1C는 두 기능 구성 통과가 조건이다. 아래는 실제 명령 순서를 재현하는 예다. A와 B의 빌드 경로는 같게 유지한다. 직접 기동한 루프백 시험 프로세스만 제어한다. 원점·발생기 빌드와 일반 단위 검사는 부하와 겹치지 않는다.

```bash
cat "$r/L1.dry" | tee "$out/L1.dry"
KUBIO="$w/kubio-A" /usr/bin/time -f %e -o "$out/L1A.time" timeout -k 1 12 \
  bash -ec 'python3 -B tests/core.py; python3 -B tests/proxy.py; python3 -B tests/reload.py' > "$out/L1A.log" 2>&1
(
  cd "$w/product"
  git apply --no-index "$r/product.patch"
  sha256sum -c "$r/B.sha256" --quiet
  cargo build --release --locked --no-default-features
  cp "$KUBIO" "$w/kubio-lean"
  cargo build --release --locked
  cp "$KUBIO" "$w/kubio-B"
)
export KUBIO="$w/kubio-B" KUBIO_LEAN="$w/kubio-lean"
sha256sum "$w/kubio-A" "$KUBIO" "$KUBIO_LEAN"
for case in core mux rehearsal regression edges drain ops; do
  name=$case
  if [ "$case" = core ]; then name=L1B; fi
  python3 -B bench/m21_checks.py "$case" --output "$out/$name.json" --dry-run
  python3 -B bench/m21_checks.py "$case" --output "$out/$name.json"
done
python3 -B tests/m21_rehearsal.py --output "$out/rehearsal.json" --check
python3 -B tests/m21_rehearsal_test.py "$out/rehearsal.json"
PYTHONPATH=bench python3 -B tests/m21_mux.py --audit "$out/mux.json"
PYTHONPATH=bench python3 -B tests/m21_drain.py --audit "$out/drain.json"
python3 -B tests/m21_edges.py --output "$out/edges.json" --check
python3 -B tests/m21_ops.py --output "$out/ops.json" --check
```

각 `.dry`에 직전 잔여 시간과 실행 명령이 있다. `.elapsed`는 기동과 종료를 포함한 경과 초와 종료 코드다. 리허설의 `.plan.json`은 측정 전 설정·판정 기준·해시, JSON은 단조 시계의 이벤트·원점·클라이언트·구조화 로그·스크레이프·정리 원장이다. `clients`와 `origins`는 합성 번호, 접근 로그는 요청 ID로 연결한다. 재시작한 원점의 자체 시계와 시험기의 수신 시각은 별개다. 결과가 완전하지 않거나 시간이 부족하면 중단한다.

```bash
cargo fmt --all -- --check
for features in '' '--no-default-features'; do
  cargo clippy --offline --locked --workspace --all-targets $features -- -D warnings
  cargo test --offline --locked --workspace --no-run $features
done
python3 -B -m unittest discover -s bench -p 'test_*.py'
python3 -B - "$out" <<'PY'
import json,sys
from pathlib import Path
out=Path(sys.argv[1])
left=30-float((out/'L1A.time').read_text())-json.loads((out/'L1B.elapsed').read_text())['elapsed_s']
print('L1 remaining',left)
if left<12: raise SystemExit('stop before L1C')
PY
echo 'L1C 12s cap including cleanup, both cargo test runs must pass' > "$out/L1C.dry"
/usr/bin/time -f %e -o "$out/L1C.time" timeout -k 1 11 bash -ec \
  'cargo test --offline --locked --workspace; cargo test --offline --locked --workspace --no-default-features' \
  > "$out/L1C.log" 2>&1
```

## 성능 L2

위와 같은 셸에서 시작한다. 배치·부하·심사 기준은 `perf.plan.json`에 봉인한다. 부하 중 빌드·검사·다른 부하를 병행하지 않는다. 측정 원점은 `origin20-target`, 장애 주입 원점은 `m21-origin-target`이다. 결과의 `samples`는 창별 계산값이고 원형 히스토그램, CPU 대기와 원점 카운터는 `perf.json`에 있다.

```bash
python3 -B bench/m21_perf.py --output "$out/perf.json" --dry-run | tee "$out/perf.dry"
/usr/bin/time -f %e -o "$out/perf.time" timeout -k 1 149 \
  python3 -B bench/m21_perf.py --output "$out/perf.json" > "$out/perf.log" 2>&1
python3 -B bench/m21_perf.py --audit "$out/perf.json" > "$out/perf-summary.json"
```

주 F에서 p99 경보가 있고 실측 잔여가 24초 이상일 때만 다음 두 쌍을 진단으로 추가한다. 동일 입력을 검사하고 두 실행의 외부 경과 시간을 합한다. 경보가 없거나 시간이 부족하면 이 단계는 건너뛴다. 이 진단으로 주 판정을 대체하지 않는다. 시료 복구 시에도 선행 시도와 중단 비용은 합산하고 불명확하면 중단한다.

```bash
python3 -B bench/m21_latency.py "$out/perf.json" "$out/latency.json" --dry-run | tee "$out/latency.dry"
/usr/bin/time -f %e -o "$out/latency.time" timeout -k 1 23 \
  python3 -B bench/m21_latency.py "$out/perf.json" "$out/latency.json" > "$out/latency.log" 2>&1
python3 -B bench/m21_latency.py "$out/perf.json" "$out/latency.json" --audit > "$out/latency-summary.json"
```

새 결과는 검토한 뒤 별도 폴더로 보존한다. 임시 인증서·키, 소켓, 컴파일 캐시를 결과에 넣지 않는다. M19 파일이나 이전 원본에 덮어쓰지 않는다.
