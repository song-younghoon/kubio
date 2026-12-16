# M29 재현과 검산

[결과](../../M29.md) · [예산과 채택 조건](plan.json) · [빌드 입력과 실행 파일](build.json) · [실행 기록](verification.txt) · [요청별 사전 판정](routes/routes.plan.json) · [원장](routes/routes.json)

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
sha256sum --quiet -c bench/results/m29/SHA256SUMS
python3 -B bench/m29_verify.py | cmp - bench/results/m29/decision.json
```

환경 준비 후 검산은 네트워크·실서버·과거 실행 파일이 필요 없다. 원장별 기대값, 도구·입력 해시, 재생성한 zipapp을 확인한다. 이전 마일스톤의 전체 검산은 당시 소스에서만 실행한다.

```bash
mkdir "$w/m28"
git archive 6822bfdb8670134be5627f84df077b6b3aad1bf9 | tar -x -C "$w/m28"
(
  cd "$w/m28"
  sha256sum --quiet -c bench/results/m28/SHA256SUMS
  python3 -B bench/m28_verify.py | cmp - bench/results/m28/decision.json
)
```

## 로컬 재실행을 위한 빌드

보관된 `dist/m24`~`dist/m28`을 사용했다. 보관본이 없는 새 체크아웃에서는 아래 루프로 과거 소스에서 별도 복구한다. 다른 빌드 경로라면 해시가 달라질 수 있으므로 새 결과로 분리한다. 기존 디렉터리는 변경하지 않는다.

```bash
for pair in 24:f192ff0d 25:041fd6ba 26:160b7f83 27:455582fa 28:6822bfdb; do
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
  git apply --no-index "$w/m28/tests/m21_origin.patch"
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
if [[ ! -e dist/m29 ]]; then
  mkdir dist/m29
  install -m 755 "$w/new/release/kubio" "$w/kubio-migrate" dist/m29/
  (cd dist/m29; sha256sum kubio kubio-migrate > SHA256SUMS)
fi
cmp dist/m29/kubio "$w/new/release/kubio"
cmp dist/m29/kubio-migrate "$w/kubio-migrate"
files=(scripts/{build_migrate.py,kubio-migrate,migrate_rules.py} scripts/migrate tests/{m29*,test_migrate*}.py bench/m29*.py examples/m29/demo.py)
ruff check "${files[@]}"
ruff format --check "${files[@]}"
bash -n bench/m29_run.sh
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
```

## 새 검증

로컬에서 비어 있는 18443·9191·9101과 M26 예제의 18080·9102를 사용한다. 충돌 시 기존 서비스를 중단하지 않는다. M28 차단 입력은 이전 zipapp으로도 그대로 확인한다. `routes`는 Caddy와 Kubio를 순차 기동하고 `walkthrough`와 `manual`은 자동·단계별 실습을 실행한다. `https`는 M27, `sessions`는 M28이다. 각 단계의 계획을 먼저 작성하고 기동부터 정리까지 누적 시간을 제한한다. 완료한 옛 시도나 수정 전 시험 장치 오류를 재현할 필요는 없다.

```bash
out=$(mktemp -d "$w/rerun.XXXXXXXX")
python3 -B bench/m29_build.py >"$out/build.json"
mkdir "$out/prior"
prior=(bench/m28_guards.py --kubio dist/m28/kubio --cli dist/m28/kubio-migrate --old dist/m27/kubio --output "$out/prior/guards.json")
python3 -B "${prior[@]}" --dry-run
python3 -B "${prior[@]}"
python3 -B bench/m28_guards.py --audit "$out/prior/guards.json"
for phase in reference smoke faults scope native regression go routes walkthrough publication sessions contracts variants http serial https shared guards negative selection boundary manual; do
  bash bench/m29_run.sh "$phase" "$out"
done
python3 -B tests/m29_https.py --audit "$out/routes/routes.json"
python3 -B tests/m29_life.py --audit "$out/walkthrough/walkthrough.json"
python3 -B tests/m29_boundary.py --audit "$out/boundary/boundary.json"
python3 -B bench/m29_guards.py --audit "$out/publication/publication.json"
```

사전 계획과 실제 실행은 한 쌍으로 사용한다. 포트·인증서·시간이 달라지므로 새 측정치를 과거 체크섬에 대입하지 않는다. 각 `elapsed` 마지막 줄이 외부 경과 초다. 실패한 단계는 보존하고 새 이름을 세 번째 인자로 주어 남은 총량 내에서만 재검사한다. `tests/m29_receipts.py`는 CLI 순위표를 읽지 않으며 `tests/m29_https.py`의 고정 사례별 예상 분기와 비식별 수신 결과를 대조한다.
