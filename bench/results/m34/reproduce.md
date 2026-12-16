# M34 독립 검산과 실제 장애 재현

[판정](../../M34.md) · [기준과 한도](plan.json) · [실행 도구와 소스](build.json) · [원장 검산 결과](decision.json) · [검사 기록](verification.txt)

## 기록만 확인하기

Linux x86_64의 새 Bash에서 저장소 루트를 사용한다. 디스크의 임시 경로에서 시작하고 `w`는 같은 셸에서만 쓴다. 공인 인증 기관·운영 설정·기존 키가 필요 없다. 첨부한 결과와 이전 과업의 파일은 그대로 둔다.

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN M21_ORIGIN PYTHONOPTIMIZE SSLKEYLOGFILE
source scripts/env.sh
w=$KUBIO_WORK
export PYTHONDONTWRITEBYTECODE=1 UV_CACHE_DIR="$w/uv" RUFF_CACHE_DIR="$w/ruff"
uv venv --python 3.13 "$w/py"
uv pip install --python "$w/py/bin/python" -r tests/m23-requirements.txt ruff==0.17.7
source "$w/py/bin/activate"
sha256sum --quiet -c bench/results/m34/SHA256SUMS
python3 -B bench/m34_verify.py | cmp - bench/results/m34/decision.json
```

M34 검산기는 실행 파일을 띄우지 않고 원본 시계·교체 명령·피어 지문·업무 영수증·주문 수·실제 수집 표본을 대조한다. 저장 당시의 CLI와 서버가 같은 결과를 보고해도 원본과 다르면 거절한다. zipapp만 임시로 재생성한다. 이후 소스가 달라진 경우 아래 M33과 같은 방법으로 M34 기록 커밋을 독립 복사한다.

```bash
mkdir "$w/m33"
git archive b38f926938f913f8f9e8bdc06c64b85c6d3e1aa6 | tar -xf - -C "$w/m33"
(
 cd "$w/m33"
 sha256sum --quiet -c bench/results/m33/SHA256SUMS
 python3 -B bench/m33_verify.py | cmp - bench/results/m33/decision.json
 python3 -B tests/m33_auto.py --replay bench/results/m32/auto/auto.json
)
```

## 빌드와 도구 확인

Rust 1.100.1, LLVM 23.1.5, OpenSSL, C 컴파일러와 CMake를 사용한다. 빈 캐시에서만 먼저 `cargo fetch --locked`로 의존성을 받는다. M33의 실행 파일·캐시·배포판에 덮어쓰지 않는다.

```bash
export KUBIO="$w/new/release/kubio" KUBIO_LEAN="$w/lean/release/kubio"
cargo fmt --all --check
for arm in new lean; do
  args=()
  if [[ $arm == lean ]]; then args=(--no-default-features); fi
  export CARGO_TARGET_DIR="$w/$arm"
  cargo clippy --offline --locked --workspace --all-targets "${args[@]}" -- -D warnings
  cargo build --release --locked --offline "${args[@]}"
  cargo test --locked --offline --workspace "${args[@]}" --bins -- --nocapture
  cargo test --locked --offline --workspace "${args[@]}" --test integration --no-run
done
export CARGO_TARGET_DIR="$w/new"
sha256sum "$KUBIO" "$KUBIO_LEAN"
python3 -B scripts/build_migrate.py --out "$w/kubio-migrate"
python3 -B scripts/migrate_rules.py
python3 -B -m unittest discover -s tests -p 'test_migrate*.py'
for bin in "$KUBIO" "$KUBIO_LEAN"; do
  PATH="$w/py/bin" KUBIO="$bin" python3 -B tests/docs.py
  "$bin" --help
  "$bin" cert events --help
done
ruff check bench/m34*.py tests/m34*.py examples/m34
ruff format --check bench/m34*.py tests/m34*.py examples/m34
```

[기존 Pebble 준비](../m33/reproduce.md#pebble-준비)와 [수집기 준비](../m33/reproduce.md#수집기-준비와-규칙-시험)의 두 셸 블록만 같은 셸에서 실행한다. 공식 배포 파일의 SHA-256을 먼저 확인한다. Pebble 2.10.3과 전용 DNS, node_exporter 1.13.1과 Prometheus 3.13.7을 루프백에서만 쓴다. 운영체제 시각과 신뢰 저장소는 변경하지 않는다.

```bash
m=examples/m34/monitor
"$PROMTOOL" check config "$m/prometheus.yml"
"$PROMTOOL" check rules "$m/alerts.yml"
"$PROMTOOL" test rules "$m/rules.test.yml"
python3 -B "$m/test_collect.py"
```

## 실제 실행

[수동 실습](../../../examples/m34/README.md)만 실행할 때는 `python3 -B examples/m34/demo.py --kubio "$KUBIO"` 한 명령이면 된다. 이때는 별도 CA와 모니터링 프로세스가 필요 없다. [모니터링 실습만 실행](../../../examples/m34/monitor/README.md)할 수도 있다.

전체를 다시 측정하려면 위 도구를 준비하고 아래처럼 **새 디렉터리**를 쓴다. 수동 실습은 이 절차에 포함된다. 각 실행기는 측정 전에 계획을 생성하고 경과 시간에 준비·실패·종료·정리를 넣는다. 루프백 실제 검증은 내부 325초에 외부 여유 5초를 더한다. HTTP/3 제외판의 별도 실습은 수동 50초 중 잔여 시간과 자체 20초 중 더 짧은 한도를 사용한다. 측정 중 다른 부하를 실행하지 않는다.

```bash
out=$(mktemp -d "$w/replay.XXXXXXXX")
python3 -B bench/m34_build.py > "$out/build.json"
for phase in cli manual auto orders regression monitor; do
  python3 -B bench/m34_run.py "$phase" "$out"
done
python3 -B bench/m34_lean.py "$out"
python3 -B examples/m34/demo.py --audit "$out/manual/manual.json"
python3 -B tests/m34_auto.py --audit "$out/auto/auto.json"
python3 -B tests/m34_orders.py --audit "$out/orders/orders.json"
python3 -B examples/m34/monitor/trial.py --audit "$out/monitor/monitor.json"
```

로컬 보관본이 없는 새 복제에서는 `build.json`에서 해당 설치본만 생략한다. 결과는 경로·시각·샘플 계정·인증서·실행 식별자마다 달라진다. 처음부터 통과했다면 저장해 둔 실패를 만들려고 반복하지 않는다. 이전 실험에서는 첫 [자동 시도](auto/time.json)에서 저장 실패 주입 전 검증 요청이 오지 않았다. 별도 주문·회귀·수집을 진행한 후 남은 75초 재실행 예산에서 `python3 -B bench/m34_run.py auto "$out" --attempt 2`를 한 번 실행하고 [두 번째 원장](auto-2/auto.json)을 검산했다. 이후 제외판 실습을 실행했다. 두 자동 시험 계획은 바이트 단위로 같다. 저장본에 대한 `bench/m34_verify.py`는 이 첫 실패까지 대조하며 새 실험 채점에는 위의 각 `--audit`를 쓴다.

실행 종료 후 생성한 서비스가 남아 있지 않은지 확인하고 보존할 원장을 복사한 뒤 **직접 만든** 작업 디렉터리만 정리한다. 실제 리프나 개인 키, 계정 자료, 경로별 원본 설정을 커밋하지 않는다.
