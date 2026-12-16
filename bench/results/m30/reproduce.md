# M30 재현과 검산

[결과](../../M30.md) · [예산과 채택 조건](plan.json) · [빌드 입력과 실행 파일](build.json) · [실행 기록](verification.txt) · [요청별 사전 판정](distribution/distribution.plan.json) · [원장](distribution/distribution.json)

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
sha256sum --quiet -c bench/results/m30/SHA256SUMS
python3 -B bench/m30_verify.py | cmp - bench/results/m30/decision.json
```

환경 준비 후 검산은 네트워크·실서버·과거 실행 파일이 필요 없다. 원장별 기대값, 도구·입력 해시, 재생성한 zipapp을 확인한다. 이전 마일스톤의 전체 검산은 당시 소스에서만 실행한다.

```bash
mkdir "$w/m29"
git archive 6d9c81fcf1dea68d1e39fd4575d2ce693c0c01cc | tar -x -C "$w/m29"
(
  cd "$w/m29"
  sha256sum --quiet -c bench/results/m29/SHA256SUMS
  python3 -B bench/m29_verify.py | cmp - bench/results/m29/decision.json
)
```

## 로컬 재실행을 위한 빌드

보관된 `dist/m24`부터 `dist/m29`까지의 실행 파일을 사용했다. 보관본이 없는 새 체크아웃에서는 아래 루프로 과거 소스에서 별도 복구한다. 다른 빌드 경로라면 해시가 달라질 수 있으므로 새 결과로 분리한다. 기존 디렉터리는 변경하지 않는다.

```bash
for pair in 24:f192ff0d 25:041fd6ba 26:160b7f83 27:455582fa 28:6822bfdb 29:6d9c81fc; do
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
  git apply --no-index "$w/m29/tests/m21_origin.patch"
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
if [[ ! -e dist/m30 ]]; then
  mkdir dist/m30
  install -m 755 "$w/new/release/kubio" "$w/kubio-migrate" dist/m30/
  (cd dist/m30; sha256sum kubio kubio-migrate > SHA256SUMS)
fi
cmp dist/m30/kubio "$w/new/release/kubio"
cmp dist/m30/kubio-migrate "$w/kubio-migrate"
files=(scripts/{build_migrate.py,kubio-migrate,migrate_rules.py} scripts/migrate tests/{m30*,test_migrate*}.py bench/m30*.py examples/m30/*.py)
ruff check "${files[@]}"
ruff format --check "${files[@]}"
bash -n bench/m30_run.sh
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

[설치본 실습](../../../examples/m30/README.md)은 분산·복구와 설정 교체를 따로 확인할 때 사용한다. 아래 전체 검사에는 실습이 포함된다. 같은 세션에서 이어서 실행한다. 새 출력 디렉터리에서만 실행하고 루프백의 18443·9191·9101·9102·18080 등을 사용 중이면 충돌하는 서비스를 변경하지 않는다. 참조판의 오류 출력에 합성 신원 표식이 나타날 수 있어 실물 계정이나 요청을 사용하지 않는다.

`baseline`은 보관한 M29 일반판과 고정 Caddy를 대조한다. `publication`은 같은 입력에 두 zipapp과 검사기를 적용한다. `distribution`과 `transport`는 생성본으로 분산·전송을 검증한다. `passive`는 성공한 두 점검 사이의 업무 실패를 별도 측정한다. `manual`은 설치본을 사용한 두 터미널 절차다. `routes`와 `walkthrough`는 M29, `sessions`는 M28, `https`는 M27 시험이다. `contracts`와 `variants`는 수동 TOML을 제외한 새 복사본에서 실행한다.

```bash
out=$(mktemp -d "$w/rerun.XXXXXXXX")
python3 -B bench/m30_build.py >"$out/build.json"
for phase in baseline reference smoke regression native go faults scope boundary distribution serial contracts variants http routes walkthrough sessions https shared guards negative selection transport publication passive manual; do
  bash bench/m30_run.sh "$phase" "$out"
done
python3 -B examples/m30/baseline.py --audit "$out/baseline/baseline.json"
python3 -B examples/m30/demo.py --audit "$out/distribution/distribution.json"
python3 -B tests/m30_faults.py --audit "$out/transport/transport.json"
python3 -B tests/m30_passive.py --audit "$out/passive/passive.json"
python3 -B bench/m30_guards.py --audit "$out/publication/publication.json"
```

실행기는 해당 단계 계획을 먼저 고정한다. 준비와 정리까지 포함한 `elapsed`의 마지막 줄을 더하고 5초 여유를 둔다. 실패하면 같은 출력 루트에서만 새 시도 이름을 세 번째 인수로 주고 남은 시간 안에서 진행한다. 포트·인증서·순환 시작점·난수 표본은 실행마다 달라질 수 있다. 보관한 계획과 판정의 검산은 위의 오프라인 명령을 사용한다. 새 실행 기록으로 기존 SHA-256이나 판정을 덮어쓰지 않는다.

이전 시험 장치 오류는 `try-*/`에 보관했다. 당시 스크립트가 필요하면 M30 소스의 독립 복사본에서 해당 시도의 `runner.diff` 하나만 `git apply --no-index --unidiff-zero`로 적용하고 같은 폴더의 계획과 해시를 대조한다. 원문 자격·본문·임시 키와 당시 오류 출력은 보관하지 않는다.
