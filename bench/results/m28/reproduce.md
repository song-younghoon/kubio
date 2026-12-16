# M28 재현과 독립 검산

[요약](../../M28.md) · [사전 판정 기준](plan.json) · [빌드 원장](build.json) · [실행과 오류](verification.txt) · [최종 결정](decision.json)

Linux x86_64, Bash, Rust 1.100.1, Caddy 2.11.9, Python 3.13.14, OpenSSL, Go 1.26.8, GNU time과 timeout을 사용했다. 이식 도구 자체는 Python 표준 라이브러리만 쓴다. 루트에서 시작한다. 기존 디렉터리와 측정 자료에 덮어쓰지 않는다.

## 기존 기록 검산

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN M21_ORIGIN PYTHONOPTIMIZE
source scripts/env.sh
w=$KUBIO_WORK
r=$PWD/bench/results/m28
export PYTHONDONTWRITEBYTECODE=1 UV_CACHE_DIR="$w/uv" RUFF_CACHE_DIR="$w/ruff"
uv venv --python 3.13 "$w/py"
uv pip install --python "$w/py/bin/python" -r tests/m23-requirements.txt ruff==0.17.7
source "$w/py/bin/activate"
sha256sum --quiet -c "$r/SHA256SUMS"
python3 -B bench/m28_verify.py | cmp - "$r/decision.json"
```

환경 준비 이후에는 서버 기동이나 다운로드가 없다. zipapp을 다시 만들고 빌드 입력·검사기·영수증과 독립 기대값을 대조한다. `tests/m28_receipts.py`가 인증·업무 관측을 합성 번호별로 대조한다. 검산기는 사본에서 7가지 불일치도 시험한다. 과거 결과에 대한 검사는 해당 소스의 복사본에서만 한다.

```bash
mkdir "$w/m27"
git archive 455582fa977da5d92e7d1d367dab71e103352e8a | tar -x -C "$w/m27"
(
  cd "$w/m27"
  sha256sum --quiet -c bench/results/m27/SHA256SUMS
  python3 -B bench/m27_verify.py | cmp - bench/results/m27/decision.json
)
```

## 실행 파일과 정적 검사

사용한 M27 일반판과 zipapp은 로컬 `dist/m27`의 보관본이다. 없다면 위 임시 복사본에서 `CARGO_TARGET_DIR="$w/previous" cargo build --release --locked`로 복원하고 `M27_KUBIO="$w/previous/release/kubio"`를 export한다. 다른 빌드 경로의 해시 일치는 가정하지 않는다. M24~26은 옛 키 거절 검사에만 사용한다.

```bash
for pair in f192ff0d:ancient 041fd6ba:old 160b7f83:base; do
  rev=${pair%:*}
  target=${pair#*:}
  mkdir "$w/src-$target"
  git archive "$rev" -- src Cargo.toml Cargo.lock rust-toolchain.toml | tar -x -C "$w/src-$target"
  (cd "$w/src-$target"; CARGO_TARGET_DIR="$w/$target" cargo build --release --locked)
done
cp -r bench/rust-origin "$w/m21-origin"
(
  cd "$w/m21-origin"
  git apply --no-index "$w/m27/tests/m21_origin.patch"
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
"$w/kubio-migrate" --version
sha256sum "$w"/{ancient,old,base,new,lean}/release/kubio "$w/kubio-migrate" \
    "$w/m21-origin-target/release/rust-origin" /usr/bin/caddy
files=(scripts/{build_migrate.py,kubio-migrate,migrate_rules.py} scripts/migrate tests/{m28*,test_migrate*}.py bench/m28*.py examples/m28/demo.py)
ruff check "${files[@]}"
ruff format --check "${files[@]}"
bash -n bench/m28_run.sh
python3 -B scripts/migrate_rules.py
python3 -B -m unittest discover -s tests -p 'test_migrate_*.py'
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

첫 후보 코드를 살펴볼 경우에만 별도 임시 복사본에서 `git apply --no-index --unidiff-zero "$r/first-candidate.patch"`로 복원한다. 최종판에 적용하지 않는다. [사전 대조](sealed-baseline/reference.json)와 [후보 대조](sealed-reference/reference.json)는 `tests/m28_reference.py`, 비교기와 게시 보호는 `bench/m28_guards.py`를 사용한다.

## 새로운 로컬 실행

원본 M26 예제의 18080, 9101, 9102가 비어 있어야 한다. 포트 충돌이 있으면 원래 프로세스에 손대지 않는다. 실제 서비스와 분리한 환경에서만 아래를 실행한다. 내부에서 기동 전 계획을 검토하거나 `--dry-run`을 먼저 실행한다. 단계마다 새 디렉터리를 사용하고 실패 시간도 유지한다. 과거 초기 후보와 준비 실패를 반복할 필요는 없다.

```bash
out=$(mktemp -d "$w/rerun.XXXXXXXX")
for phase in baseline reference faults sessions scope publication smoke native contracts variants http regression serial negative selection https shared guards go walkthrough; do
  bash bench/m28_run.sh "$phase" "$out"
done
python3 -B tests/m28_https.py --audit "$out/sessions/auth.json"
python3 -B tests/m28_faults.py --audit "$out/faults/faults.json"
python3 -B tests/m28_scope.py --audit "$out/scope/scope.json"
python3 -B bench/m28_guards.py --audit "$out/publication/guards.json"
```

여기서 `sessions`는 M28 차등 시험이고 `https`는 기존 M27 회귀다. `contracts`는 수동 TOML을 복사하지 않는다. 시간은 각 `elapsed` 마지막 줄의 초를 합산한다. 새 실행은 포트·인증서·세션·시계가 달라져 각 실행의 계획으로 검산한다. 초기 기록의 `first-reference`, `try-*` 및 로그 집계 보완 전후 자료를 최종 성공 건수에 합치지 않는다.
