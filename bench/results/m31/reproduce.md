# M31 재현과 검산

[결과](../../M31.md) · [예산과 채택 조건](plan.json) · [빌드 입력과 실행 파일](build.json) · [실행 기록](verification.txt) · [요청별 사전 판정](windows/windows.plan.json) · [원장](windows/windows.json)

Linux x86_64, Bash, Rust 1.100.1, Python 3.13.14, Caddy v2.11.9, OpenSSL, Go 1.26.8, GNU time과 timeout을 사용했다. 저장소 루트에서 실행한다. 검사 도구는 시험 의존성이 필요하며 설치된 zipapp 자체는 표준 라이브러리만 쓴다.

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
sha256sum --quiet -c bench/results/m31/SHA256SUMS
python3 -B bench/m31_verify.py | cmp - bench/results/m31/decision.json
```

환경 준비 후 검산은 네트워크·실서버·과거 실행 파일이 필요 없다. 원장별 기대값, 도구·입력 해시, 재생성한 zipapp을 확인한다. 이전 마일스톤의 전체 검산은 당시 소스에서만 실행한다.

```bash
mkdir "$w/m30"
git archive 205202f60c035a0764fbac1a37a07a33e83e6ae7 | tar -x -C "$w/m30"
(
  cd "$w/m30"
  sha256sum --quiet -c bench/results/m30/SHA256SUMS
  python3 -B bench/m30_verify.py | cmp - bench/results/m30/decision.json
)
```

## 로컬 재실행을 위한 빌드

보관된 `dist/m24`부터 `dist/m30`까지의 실행 파일을 사용했다. 보관본이 없는 새 체크아웃에서는 아래 루프로 과거 소스에서 별도 복구한다. 다른 빌드 경로라면 해시가 달라질 수 있으므로 새 결과로 분리한다. 기존 디렉터리는 변경하지 않는다.

```bash
for pair in 24:f192ff0d 25:041fd6ba 26:160b7f83 27:455582fa 28:6822bfdb 29:6d9c81fc 30:205202f6; do
  n=${pair%:*}
  dir=dist/m$n
  if [[ ! -e $dir ]]; then
    mkdir -p "$w/src$n" "$dir"
    git archive "${pair#*:}" -- src Cargo.toml Cargo.lock rust-toolchain.toml scripts | tar -x -C "$w/src$n"
    (cd "$w/src$n"; CARGO_TARGET_DIR="$w/bin$n" cargo build --release --locked)
    install -m 755 "$w/bin$n/release/kubio" "$dir/kubio"
    python3 -B "$w/src$n/scripts/build_migrate.py" --out "$dir/kubio-migrate"
    (cd "$dir"; sha256sum kubio kubio-migrate > SHA256SUMS)
  fi
  (cd "$dir"; sha256sum -c SHA256SUMS)
done
for pair in 24:ancient 25:old 26:base; do
  target="$w/${pair#*:}/release"
  mkdir -p "$target"
  cp "dist/m${pair%:*}/kubio" "$target/"
done
cp -r bench/rust-origin "$w/m21-origin"
(
  cd "$w/m21-origin"
  git apply --no-index "$w/m30/tests/m21_origin.patch"
  CARGO_TARGET_DIR="$w/m21-origin-target" cargo +1.100.1 build --release --locked
)
cargo fmt --all -- --check
for arm in new lean; do
  args=()
  if [[ $arm == lean ]]; then args=(--no-default-features); fi
  (
    export CARGO_TARGET_DIR="$w/$arm"
    cargo build --locked --release "${args[@]}"
    cargo clippy --locked --workspace --all-targets "${args[@]}" -- -D warnings
    cargo test --offline --locked --workspace "${args[@]}" --no-run
  )
done
python3 -B scripts/build_migrate.py --out "$w/kubio-migrate"
python3 -B scripts/build_migrate.py --out "$w/check-zip"
cmp "$w/check-zip" "$w/kubio-migrate"
if [[ ! -e dist/m31 ]]; then
  mkdir dist/m31
  install -m 755 "$w/new/release/kubio" "$w/kubio-migrate" dist/m31/
  (cd dist/m31; sha256sum kubio kubio-migrate > SHA256SUMS)
fi
cmp dist/m31/kubio "$w/new/release/kubio"
cmp dist/m31/kubio-migrate "$w/kubio-migrate"
files=(scripts/{build_migrate.py,kubio-migrate,migrate_rules.py} scripts/migrate tests/{m31*,test_migrate*}.py bench/m31*.py examples/m31/*.py)
ruff check "${files[@]}"
ruff format --check "${files[@]}"
bash -n bench/m31_run.sh
python3 -B scripts/migrate_rules.py
python3 -B -m unittest discover -s tests -p 'test_migrate*.py'
KUBIO="$w/new/release/kubio" CADDY=/usr/bin/caddy python3 -B tests/docs.py
go test -c -o "$w/load.test" bench/load.go bench/load_test.go
go test -c -o "$w/m10.test" bench/m10load/*.go
root=$PWD
mkdir "$w/test22"
cp bench/m10load/main{,_test}.go bench/m{12,13,17,19,20,22}load_test.go bench/m13_dist_test.go "$w/test22"
(
  cd "$w/test22"
  for delta in m12load m13load m13_dist m17load m19load m20load m22load; do
    git apply --no-index "$root/bench/$delta.patch"
  done
  go test -c -o "$w/m22load.test" ./*.go
  go vet ./*.go
)
go vet bench/load.go bench/load_test.go
go vet bench/m10load/*.go
```

## 새 검증

보관된 결과는 덮어쓰지 않는다. 다음은 직접 실행할 때만 사용한다. 자동 재개하지 않는다. `preflight`는 참조판만 먼저 시험한다. `windows`와 `life`는 각각 [업무 계획](windows/windows.plan.json)과 [세대 계획](life/life.plan.json)을 참고한다. 각 실행기는 사전 검사 후 별도 디렉터리에 기록한다. `demo`는 설치본 반복 실습이며 독립 조건 수에는 넣지 않는다.

```bash
export CADDY=/usr/bin/caddy
out=$(mktemp -d "$w/replay.XXXXXXXX")
python3 -B bench/m31_build.py >"$out/build.json"
for phase in preflight life reference smoke regression go windows publication contracts variants native faults scope boundary distribution transport passive serial http routes walkthrough sessions https shared guards selection negative admin demo; do
  bash bench/m31_run.sh "$phase" "$out"
done
python3 -B examples/m31/demo.py --audit "$out/windows/windows.json"
python3 -B tests/m31_life.py --audit "$out/life/life.json"
python3 -B bench/m31_guards.py --audit "$out/publication/publication.json"
python3 -B tests/m31_admin.py --audit "$out/admin/admin.json"
```

독립 검산기는 보관본의 실행 파일과 입력 해시까지 고정한다. 다른 빌드 경로·컴파일러·실행 파일로 만든 새 원장은 위처럼 별도 검산한다. 합계 330초에 준비·정리·중단도 포함한다. 실행기 안에서 경과 시간을 누적하고 5초를 남긴다. 실패한 시도는 원본을 남기고 남은 예산만 사용한다. 이전 시험 전체, 외부 부하, L3·L4와 PGO를 실행하지 않는다.

실습만 할 때는 [설치 및 한 줄 실행](../../../examples/m31/README.md)을 따른다. 임시 키·자격과 실행 파일은 원장에 포함하지 않는다. 검산이 끝나면 이 작업에서 직접 만든 임시 폴더만 정리한다.
