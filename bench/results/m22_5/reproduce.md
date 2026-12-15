# M22.5 검산과 재현

[판정](../../M22_5.md) · [기록](../../../docs/verification/m22_5-linux-x86_64.txt) · [배포 빌드](../../../docs/release.md). Linux x86_64 GNU, Bash에서 저장소 루트로 이동한다. 이후 마일스톤에서는 M22.5 커밋의 별도 복사본을 사용한다. 이전 원본을 출력 디렉터리로 지정하지 않는다.

## 기존 원본만 확인

Python 3.13, zstd와 `tests/requirements.txt`가 있으면 설치 부분을 생략한다. 최적화 모드 없이 실행한다. 원본 검산에는 서버, Git 제외 파일, Rust 컴파일이나 네트워크가 필요 없다.

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN
source scripts/env.sh
root=$PWD
w=$KUBIO_WORK
r=$root/bench/results/m22_5
base=301022dea0bb1b722b47b4a8121567cdee8a00d4
export PYTHONDONTWRITEBYTECODE=1 RUFF_CACHE_DIR="$w/ruff" UV_CACHE_DIR="$w/uv-cache"
uv venv --python 3.13 "$w/py"
uv pip install --python "$w/py/bin/python" -r tests/requirements.txt ruff==0.17.7
source "$w/py/bin/activate"
```

```bash
sha256sum --quiet -c "$r/SHA256SUMS"
python3 -B bench/m22_5_deps.py "$r/deps"
python3 -B bench/m22_5_verify.py | cmp - "$r/decision.json"
if test -f dist/m22_5/kubio-X; then
    (cd dist/m22_5 && sha256sum --quiet -c SHA256SUMS)
    python3 -B bench/m22_5_verify.py --release dist/m22_5/kubio-X | cmp - "$r/decision.json"
fi
```

`m22_5_verify.py`는 제품·빌드 입력과 잠금 파일, 계약·장애, 각 구간의 순서·응답·통계, 요청 원장과 소요 시간을 다시 확인한다. 정식 릴리스 조회와 RustSec 검사는 아래의 별도 절차다. 오프라인 결과는 저장한 시점에 한정된다. 이전 제품 검증은 다음처럼 분리한다.

```bash
mkdir "$w/base-src"
git archive "$base" | tar -xf - -C "$w/base-src"
(
    cd "$w/base-src"
    sha256sum --quiet -c bench/results/m22/SHA256SUMS
    python3 -B bench/m22_verify.py | cmp - bench/results/m22/decision.json
)
```

## 빌드 재현

동일한 셸에서 진행한다. [도구 버전](build/after.txt), [대상과 해시](build/arms.json), [빌드 인자](build/general.json)를 대조한다. 절대 경로·네이티브 빌드 환경이 다르면 바이트가 달라질 수 있다. 전용 Cargo 홈을 사용했고 당시에는 레지스트리 캐시를 복사한 뒤 추가 파일을 받았다. 새 환경에서는 아래 fetch로 채운다. 빌드 중 RUSTFLAGS나 프로파일 override를 적용하지 않는다.

```bash
export CARGO_HOME="$w/cargo" CADDY=/usr/bin/caddy
rustup toolchain install 1.98.0 --profile minimal --no-self-update
rustup toolchain install 1.100.1 --profile minimal --component rustfmt,clippy,llvm-tools-preview --no-self-update
rustup show active-toolchain
rustc -Vv
cargo -Vv
curl -fsSL https://static.rust-lang.org/dist/channel-rust-stable.toml -o "$w/stable.toml"
head -6 "$w/stable.toml"
for path in . bench/rust-origin; do
    (cd "$w/base-src/$path" && cargo +1.98.0 fetch --locked)
    (cd "$path" && cargo fetch --locked)
done
for arm in A R; do
    rust=1.98.0
    if test "$arm" = R; then rust=1.100.1; fi
    (
        cd "$w/base-src"
        export CARGO_TARGET_DIR="$w/target-$arm"
        cargo "+$rust" build --release --locked --offline
        cp "$CARGO_TARGET_DIR/release/kubio" "$w/kubio-$arm"
    )
done
cargo fmt --all -- --check
for arm in X lean; do
    flags=()
    if test "$arm" = lean; then flags=(--no-default-features); fi
    (
        export CARGO_TARGET_DIR="$w/target-$arm"
        cargo clippy --workspace --all-targets --locked --offline "${flags[@]}" -- -D warnings
        cargo test --workspace --locked --offline --no-run "${flags[@]}"
        cargo build --locked --offline --release "${flags[@]}"
        cp "$CARGO_TARGET_DIR/release/kubio" "$w/kubio-$arm"
    )
done
(
    cd bench/rust-origin
    export CARGO_TARGET_DIR="$w/target-origin"
    cargo fmt --all -- --check
    cargo clippy --workspace --all-targets --locked --offline -- -D warnings
    cargo test --locked --offline --no-run
    cargo build --release --locked --offline
)
test ! -e "$w/clean-X"
CARGO_TARGET_DIR="$w/clean-X" cargo build --release --locked --offline
cmp "$w/kubio-X" "$w/clean-X/release/kubio"
sha256sum "$w"/kubio-{A,R,X,lean}
ruff check bench/*m22_5*.py scripts/release*.py bench/test_release.py
ruff format --check bench/*m22_5*.py
ruff format --check --line-length 100 scripts/release*.py bench/test_release.py
python3 -B -m unittest discover -s bench -p 'test_*.py'
```

일반 배포 스크립트는 비교용 `target-A`와 다른 `$w/A`를 사용한다. 아래 명령은 학습과 계측 빌드를 실행하지 않는다. M19의 로컬 비공개 묶음이 있을 때만 호환성 거절을 확인한다.

```bash
python3 -B scripts/release.py baseline --dry-run
python3 -B scripts/release.py all --dry-run
if test -d dist/m19/private/pgo; then
    if python3 -B scripts/release.py build --profile-dir dist/m19/private/pgo --dry-run >"$w/reject" 2>&1; then
        exit 1
    fi
    grep 'ValueError: incompatible profile or training manifest' "$w/reject"
fi
python3 -B scripts/release.py prepare
python3 -B scripts/release.py baseline
cmp "$w/kubio-X" "$w/A/release/kubio"
```

## 버전 재조사와 감사

두 폴더를 대상으로 cargo metadata와 tree를 `--locked --offline --all-features`로 읽는다. tree는 `--target all -e normal,build,dev,features`를 사용한다. 새 캡처는 최신 시점이 달라질 수 있다. 과거에는 별도 후보 복사본에서 각 잠금 파일에 `cargo +1.100.1 update`를 먼저 적용했다. 중간 잠금은 [서버](deps/candidate-range.lock)와 [원점](deps/rust-origin-range.lock)에 남겼다. 서버 선언과 API 이식 뒤 다시 update했다. 재빌드에는 저장소의 최종 잠금 파일을 사용한다.

```bash
python3 -B bench/m22_5_deps.py "$w/snapshot" --capture "$w/base-src" --cache "$w/index"
for path in . bench/rust-origin; do
    (cd "$path" && cargo update --offline --dry-run --verbose)
done
CARGO_TARGET_DIR="$w/audit-target" cargo install cargo-audit --version 0.23.0 --locked \
    --no-default-features --debug --root "$w/audit" --jobs 5
git clone https://github.com/RustSec/advisory-db.git "$w/advisory-db"
git -C "$w/advisory-db" switch --detach e38d1f9528843c0beafa140dfd9f646e74728dec
for phase in base-src candidate; do
    dir=$root
    if test "$phase" = base-src; then dir="$w/base-src"; fi
    for name in kubio rust-origin; do
        path=.
        if test "$name" = rust-origin; then path=bench/rust-origin; fi
        "$w/audit/bin/cargo-audit" audit --db "$w/advisory-db" --no-fetch \
            --file "$dir/$path/Cargo.lock" --json > "$w/audit-$phase-$name.json"
    done
done
```

## 별도 단기 시험 준비

이하 절차는 요청받은 새 검증에만 사용한다. 같은 셸에서 로컬 Caddy 2.11.9, Go 1.26.8, GNU time, taskset, OpenSSL, HTTP/2 지원 curl, cgroup v2와 [CPU 배치](main.plan.json)를 준비한다. [Pebble 준비 절차](../../../docs/tls.md#자동-검증)의 다운로드·체크섬·압축 해제 부분만 `work="$w/pebble"`에 적용해 PEBBLE과 CHALLTESTSRV를 설정한다. [사용한 해시](build/pebble.txt)를 확인한다. 서비스 계약에는 기존 B도 필요하다. 로컬 `dist/m22/kubio-B`가 없으면 [기존 복원 절차](../m22/reproduce.md)에 따라 BASE 복사본에서 당시 Rust 1.98.0과 빌드 경로로 복원한다. 해시가 일치하지 않으면 고정 대조판 시험을 중단한다. 기존 대조판 파일은 Git에 포함하지 않는다.

```bash
: "${PEBBLE:?}" "${CHALLTESTSRV:?}"
export PEBBLE CHALLTESTSRV
cp dist/m22/kubio-B "$w/kubio-B"
echo "fa08ccdc1f3d4ac1e9269c09149b0f6bb3115c778c3fc91cde80889f3edd8453  $w/kubio-B" | sha256sum -c -
(cd "$w/base-src" && bash bench/build_m22tools.sh)
for name in m20-origin m21-origin; do
    cp -r "$w/base-src/bench/rust-origin" "$w/$name"
done
(
    cd "$w/m20-origin"
    for delta in m17origin m19origin m20origin; do
        git apply --no-index "$w/base-src/bench/$delta.patch"
    done
    CARGO_TARGET_DIR="$w/origin20-target" cargo +1.98.0 build --release --locked --offline
)
(
    cd "$w/m21-origin"
    git apply --no-index "$w/base-src/tests/m21_origin.patch"
    CARGO_TARGET_DIR="$w/m21-origin-target" cargo +1.98.0 build --release --locked --offline
)
export KUBIO="$w/kubio-X" KUBIO_LEAN="$w/kubio-lean" PYTHONPATH=bench
python3 -B - <<'PY'
from m8 import openssl, work
p = work() / "m8-certs"
p.mkdir(mode=0o700)
openssl(p)
PY
out=$(mktemp -d "$w/out.XXXXXXXX")
```

## 사전 계획과 실행

같은 출력 경로, 장비, 부팅 세션, 바이너리와 원점을 유지한다. 전용 셸에서 빌드와 다른 부하를 정지한 뒤 실행한다. 각 단계별 사전 계획을 확인한다. 총 330초에 도달하면 그 시점의 기록을 보존하고 종료한다. 한도를 채우려고 재시도하지 않는다.

```bash
for phase in L1 compat; do
    /usr/bin/time -f %e -o "$out/$phase.dry.time" \
        python3 -B bench/m22_5_checks.py "$phase" "$out/checks" --dry-run | tee "$out/$phase.dry"
    /usr/bin/time -f %e -o "$out/$phase.time" \
        python3 -B bench/m22_5_checks.py "$phase" "$out/checks" | tee "$out/$phase.log"
done
python3 -B bench/m22_5_checks.py audit "$out/checks" > "$out/checks-summary.json"
for phase in main aux; do
    args=()
    limit=149
    if test "$phase" = aux; then args=(--cases FH); limit=59; fi
    cmd=(python3 -B bench/m22_5_perf.py "$phase" "$out/$phase.json" "${args[@]}")
    /usr/bin/time -f %e -o "$out/$phase.dry.time" "${cmd[@]}" --dry-run | tee "$out/$phase.dry"
    /usr/bin/time -f %e -o "$out/$phase.time" timeout -k 1 "$limit" "${cmd[@]}" | tee "$out/$phase.log"
    python3 -B bench/m22_5_report.py "$out/$phase.json" > "$out/$phase-summary.json"
done
python3 -B - "$out" <<'PY'
from pathlib import Path
import sys
from m22_5_verify import elapsed
print(elapsed(Path(sys.argv[1]), dict(L1=30, compat=90, main=150, aux=60)))
PY
```

`main`은 H(32), W(128), F(12,000 RPS) 순이다. 이번 보조 단계는 F 경보 때문에 FH를 선택했다. `*.bin.gz`는 고정 부하의 요청별 시간 원장이다. 보조 요약은 주 비교와 별도로 읽는다. 결과를 보존한 뒤 이번에 생성한 임시 작업 디렉터리만 정리한다. 키·캐시·실행 파일은 공개 원본에서 제외한다.
