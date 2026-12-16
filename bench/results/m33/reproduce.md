# M33 재현과 독립 검산

[판정표](../../M33.md) · [소스·환경·도구 SHA-256](build.json) · [결과](decision.json) · [검사 기록](verification.txt)

Linux x86_64, Bash, GNU patch, Rust 1.100.1, Python 3.13.14, OpenSSL 3.5.5 기준이다. 저장소 루트에서 새 셸로 시작한다. 첫 설치만 패키지 다운로드가 필요하다. 개인 키나 운영 설정은 필요 없다.

## 오프라인 검산

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN M21_ORIGIN PYTHONOPTIMIZE
source scripts/env.sh
w=$KUBIO_WORK
export PYTHONDONTWRITEBYTECODE=1 UV_CACHE_DIR="$w/uv" RUFF_CACHE_DIR="$w/ruff"
uv venv --python 3.13 "$w/py"
uv pip install --python "$w/py/bin/python" -r tests/m23-requirements.txt ruff==0.17.7
source "$w/py/bin/activate"
sha256sum --quiet -c bench/results/m33/SHA256SUMS
python3 -B bench/m33_verify.py | cmp - bench/results/m33/decision.json
python3 -B tests/m33_auto.py --replay bench/results/m32/auto/auto.json
```

검산기는 저장된 원장과 도구 표식, 실행 시간, 경계값, 인증·업무·발급 영수증, 수집 결과를 대조한다. 임시 경로에서 이식 CLI를 재생성하고 첫 수집기의 시험 코드를 역패치해 실패 시점 입력도 확인한다. 기존 서버를 실행하거나 인증서를 발급하지 않는다. 보존한 M32 전체 판정은 이전 코드의 독립 복사본에서만 확인한다.

```bash
mkdir "$w/m32"
git archive 8017e6ad83f390942edabdb153e258e7c7683c9f | tar -x -C "$w/m32"
(
  cd "$w/m32"
  sha256sum --quiet -c bench/results/m32/SHA256SUMS
  python3 -B bench/m32_verify.py | cmp - bench/results/m32/decision.json
)
```

## 새 일반판과 기능 제외판

같은 셸에서 실행한다. Cargo 캐시가 없다면 먼저 `cargo fetch --locked`를 사용한다. 머신과 빌드 경로에 따라 해시가 다를 수 있다. 예전 배포판과 실험 출력에 덮어쓰지 않는다.

```bash
export KUBIO="$w/new/release/kubio" KUBIO_LEAN="$w/lean/release/kubio"
cargo fmt --all --check
for arm in new lean; do
 args=()
 if [[ $arm == lean ]]; then args=(--no-default-features);fi
 export CARGO_TARGET_DIR="$KUBIO_WORK/$arm"
 {
 cargo clippy --offline --locked --workspace --all-targets "${args[@]}" -- -D warnings
 cargo build --release --locked --offline "${args[@]}"
 cargo test --locked --offline --workspace "${args[@]}" --bins
 cargo test --locked --offline --workspace "${args[@]}" --test integration --no-run
 } >"$KUBIO_WORK/build-$arm" 2>&1
done
sha256sum "$KUBIO" "$KUBIO_LEAN"
python3 -B scripts/build_migrate.py --out "$w/kubio-migrate"
python3 -B scripts/migrate_rules.py
python3 -B -m unittest discover -s tests -p 'test_migrate*.py'
for bin in "$KUBIO" "$KUBIO_LEAN"; do
  PATH="$w/py/bin" KUBIO="$bin" python3 -B tests/docs.py
done
ruff check bench/m33*.py tests/m33*.py examples/m33/*.py examples/m33/monitor/*.py
ruff format --check bench/m33*.py tests/m33*.py examples/m33/*.py examples/m33/monitor/*.py
```

## Pebble 준비

같은 `w`를 쓴다. 전용 DNS와 시험용 루프백 HTTP-01·TLS-ALPN-01로 한정한다. 시험기 내부에서 루트와 임시 계정을 준비한다. 수동 실습과 오프라인 검산에서는 다음 두 바이너리가 필요 없다.

```bash
(
  cd "$w"
  for tool in pebble pebble-challtestsrv; do
    file="$tool-linux-amd64.tar.gz"
    curl -fLsS -O "https://github.com/letsencrypt/pebble/releases/download/v2.10.3/$file"
  done
  sha256sum -c <<'HASHES'
7e33cf3e426b67e9e647c44e8cc91683caa8ab331f7a99e5e27fcee291c4c7e2  pebble-linux-amd64.tar.gz
00b2c5ef525cd8ad56cda898a7cac6169a10b0fd3f2a7456fe0cec92e7b36cb6  pebble-challtestsrv-linux-amd64.tar.gz
HASHES
  for tool in pebble pebble-challtestsrv; do
    tar -xzf "$tool-linux-amd64.tar.gz"
    chmod u+x "$tool-linux-amd64/linux/amd64/$tool"
  done
)
export PEBBLE="$w/pebble-linux-amd64/linux/amd64/pebble"
export CHALLTESTSRV="$w/pebble-challtestsrv-linux-amd64/linux/amd64/pebble-challtestsrv"
```

## 수집기 준비와 규칙 시험

같은 셸에서 아래를 실행한다. [개별 수집 실습](../../../examples/m33/monitor/README.md)도 가능하다.

```bash
m=$PWD/examples/m33/monitor
mkdir "$w/prom"
(
  cd "$w/prom"
  a=prometheus-3.13.7.linux-amd64
  b=node_exporter-1.13.1.linux-amd64
  curl -fLsS -O "https://github.com/prometheus/prometheus/releases/download/v3.13.7/$a.tar.gz"
  curl -fLsS -O "https://github.com/prometheus/node_exporter/releases/download/v1.13.1/$b.tar.gz"
  sha256sum -c <<'HASHES'
69b8fa6c5edd912da5f5ad1d8a89520c325cd859a0838b30bf98621e593dac89  prometheus-3.13.7.linux-amd64.tar.gz
5c00c5234f1ee45900b25539a5a0ab82146a098c15c16a4ec3bc855b597a6477  node_exporter-1.13.1.linux-amd64.tar.gz
HASHES
  tar -xzf "$a.tar.gz" --strip-components=1 "$a/prometheus" "$a/promtool"
  tar -xzf "$b.tar.gz" --strip-components=1 "$b/node_exporter"
)
export PROMETHEUS="$w/prom/prometheus" PROMTOOL="$w/prom/promtool" NODE_EXPORTER="$w/prom/node_exporter"
"$PROMTOOL" check config "$m/prometheus.yml"
"$PROMTOOL" check rules "$m/alerts.yml"
"$PROMTOOL" test rules "$m/rules.test.yml"
python3 -B "$m/test_collect.py"
```

## 새 실서버 검증

저장된 원장과 별도의 빈 폴더에서만 재현한다. `m33_run.py`는 각 시도마다 기대값과 실행 상한을 포함한 계획 파일을 먼저 생성한다. 정리·실패 시도도 `time.json`에 포함한다. 누적 시간에서 남은 예산과 각 단계 상한 중 더 작은 값을 쓴다. 내부 마감 325초와 바깥 준비·정리 5초를 합쳐 최대 330초다. 수정된 수집 시험은 첫 실행에 바로 사용한다. 저장된 최초 4초 대기 실패를 의도적으로 재현하지 않는다.

```bash
out=$(mktemp -d "$w/replay.XXXXXXXX")
python3 -B bench/m33_build.py >"$out/build.json"
for phase in manual auto monitor orders admin regression pressure; do
  python3 -B bench/m33_run.py "$phase" "$out"
done
python3 -B examples/m33/demo.py --audit "$out/manual/manual.json"
python3 -B tests/m33_auto.py --audit "$out/auto/auto.json"
python3 -B examples/m33/monitor/trial.py --audit "$out/monitor/monitor.json"
python3 -B tests/m32_orders.py --audit "$out/orders/orders.json"
PYTHONPATH=tests python3 -B -c 'from pathlib import Path; import m33_pressure, sys; print(m33_pressure.audit(Path(sys.argv[1])))' "$out/pressure/pressure.json"
```

각 검증군의 실행 원본은 [수동](manual/manual.plan.json), [자동](auto/auto.plan.json), [처음 수집](monitor/monitor.plan.json), [수집 보강](monitor-2/monitor.plan.json), [기존 주문](orders/orders.plan.json), [관리](admin/admin.plan.json), [통합](regression/regression.plan.json), [출력 정체](pressure/pressure.plan.json)에 있다. 최초에는 `manual auto monitor orders admin regression`을 실행하고, `python3 -B bench/m33_run.py monitor "$out" --attempt 2`로 수집 대기를 분리했다. 이후 남은 예산에서 `pressure`를 추가했다. 수정 전후의 수집 시험은 [차이](monitor/to-final.patch)를 보존했다. 과거 판정기에 새 결과를 덮어쓰지 않는다.

배포판은 로컬 확인용으로 `dist/m33`에 복사하고 SHA-256을 대조했다. 바이너리를 Git에 넣지 않는다. 새 복사본에 해당 파일이 없으면 `m33_build.py`는 설치본 항목을 생략한다. 회귀 시험은 새로 빌드한 `KUBIO`와 명시한 Cargo 출력 경로를 사용한다.
