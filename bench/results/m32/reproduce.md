# M32 재현과 검산

[결과](../../M32.md) · [최초 계획](plan.json) · [최종 계획](final-plan.json) · [입력·도구 해시](build.json) · [판정](decision.json) · [검사 기록](verification.txt)

Linux x86_64, Bash, GNU patch, Python 3.13.14, Rust 1.100.1, Go 1.26.8, OpenSSL 3.5.5를 사용했다. 저장소 루트에서 시작한다. 오프라인 검산은 준비된 Python 환경과 소스만 필요하다. 설치가 필요한 경우에만 아래 uv 단계를 실행한다.

## 보관 원장 검산

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN M21_ORIGIN PYTHONOPTIMIZE
source scripts/env.sh
w=$KUBIO_WORK
export PYTHONDONTWRITEBYTECODE=1 UV_CACHE_DIR="$w/uv" RUFF_CACHE_DIR="$w/ruff"
uv venv --python 3.13 "$w/py"
uv pip install --python "$w/py/bin/python" -r tests/m23-requirements.txt ruff==0.17.7
source "$w/py/bin/activate"
sha256sum --quiet -c bench/results/m32/SHA256SUMS
python3 -B bench/m32_verify.py | cmp - bench/results/m32/decision.json
```

최종 바이너리와 로컬 CA를 재실행하지 않는다. 검산기는 소스와 zipapp, 도구별 표식, 입력 설정 해시와 사건 순서, 클라이언트·승인·원점 영수증, 만료 경계 및 시간 예산을 검사한다. `guard`는 중간판, `guard/preview`는 최초 후보 기록이다. 각 `to-final.patch`를 임시 복사본에서 한 단계씩 역적용하고 당시 입력 해시와 판정도 확인한다. 초기 POST 판정기의 [수정 전후](guard/preview/orders/chronology.patch)는 별도로 보관한다. 이전 원장 재생은 최종 분모에 더하지 않는다.

기준 커밋을 확인하려면 별도의 소스 복사본에서 실행한다.

```bash
mkdir "$w/m31"
git archive 9fb03b34b50f37a59fa9df6ae655dc1e4da36c2c | tar -x -C "$w/m31"
(
  cd "$w/m31"
  sha256sum --quiet -c bench/results/m31/SHA256SUMS
  python3 -B bench/m31_verify.py | cmp - bench/results/m31/decision.json
)
```

## 새로 빌드하고 검사하기

설치된 도구 체인과 기존 잠금 파일을 쓴다. Cargo 캐시가 비어 있으면 먼저 `cargo fetch --locked`로 준비한다. 보관 바이너리는 그대로 둔다. 경로에 따라 해시가 달라질 수 있다.

```bash
export KUBIO="$w/new/release/kubio" KUBIO_LEAN="$w/lean/release/kubio"
cargo fmt --all --check
for arm in new lean;do
args=()
if [[ $arm == lean ]]; then args=(--no-default-features);fi
export CARGO_TARGET_DIR="$KUBIO_WORK/$arm"
cargo clippy --offline --locked --workspace --all-targets "${args[@]}" -- -D warnings
cargo build --release --locked --offline "${args[@]}"
cargo test --locked --offline --workspace "${args[@]}" --bins
cargo test --locked --offline --workspace "${args[@]}" --test integration --no-run
done
python3 -B scripts/build_migrate.py --out "$w/kubio-migrate"
python3 -B scripts/migrate_rules.py
python3 -B -m unittest discover -s tests -p 'test_migrate*.py'
python3 -B tests/docs.py
ruff check bench/m32*.py examples/m32/*.py tests/m32*.py
ruff format --check bench/m32*.py examples/m32/*.py tests/m32*.py
go vet bench/load.go bench/load_test.go
go vet bench/m10load/*.go
go test -c -o "$w/load.test" bench/load.go bench/load_test.go
go test -c -o "$w/m10.test" bench/m10load/*.go
```

`tests/docs.py`는 Caddy가 설치되어 있으면 기존 문서의 Caddyfile도 adapt한다. 두 실습에는 필요 없다. [예제](../../../examples/m32/README.md)에서 개별 기동 절차를 확인한다. `bench/m32_build.py`는 로컬 보관본 `dist/m31`과 `dist/m32`가 모두 있을 때 사용하는 측정 환경 기록기다. 보관된 해시와 다른 새 빌드를 과거 실행으로 분류하지 않는다.

## 로컬 실제 시험

예약 이름과 전용 DNS만 사용한다. 아래 설치는 [Pebble 준비](../../../docs/tls.md#자동-검증)와 같다. `tests/tls.py --pebble`의 대기 구간은 새 시험에 통합했으므로 별도 실행할 필요가 없다.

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
out=$(mktemp -d "$w/replay.XXXXXXXX")
for phase in manual orders auto admin regression; do
  python3 -B bench/m32_run.py "$phase" "$out"
done
python3 -B examples/m32/demo.py --audit "$out/manual/manual.json"
python3 -B tests/m32_orders.py --audit "$out/orders/orders.json"
python3 -B tests/m32_auto.py --audit "$out/auto/auto.json"
```

실행기는 각 단계의 계획을 먼저 저장한다. 회귀는 명령 목록과 예상 시간을 남긴 후 실행한다. 모든 단계의 시작·정리·실패 시간은 같은 결과 디렉터리의 `time.json`을 합산한다. 330초 중 바깥 여유 5초를 뺀 남은 시간에 제한한다. 기록이 있는 디렉터리에 덮어쓰지 않는다. 실제 실행의 세 후보는 순서대로 이동·보존한 뒤 같은 루트에서 시간을 합산했다. 한 번의 재현은 현행 바이너리만 쓴다. 시험용 키와 계정은 일회용 작업 디렉터리에서만 사용한다. 종료 후 사용자 파일과 구분해 이번에 만든 디렉터리만 정리한다.
