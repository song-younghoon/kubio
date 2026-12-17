#!/usr/bin/env bash
# M36 재현 전용. 지정한 한 단계만 수행한다. 실서버 기동은 m36_run.py에서 한다.
set -euo pipefail
umask 077
root=$(cd "$(dirname "$0")/.." && pwd -P)
cd "$root"
w=${KUBIO_WORK:?먼저 새 셸에서 scripts/env.sh를 불러오세요}
if [[ $w != /* || ! -d $w || $w != "$(realpath "$w")" || $w == "$root" || $w == / ]]; then
    echo 'KUBIO_WORK에는 비공개 시험 디렉터리의 실제 절대 경로를 지정하세요.' >&2
    exit 2
fi
out=$w/results
export PYTHONDONTWRITEBYTECODE=1 CARGO_BUILD_JOBS=10
unset RUSTUP_TOOLCHAIN RUSTFLAGS CARGO_ENCODED_RUSTFLAGS SSLKEYLOGFILE PYTHONOPTIMIZE
unset CARGO_BUILD_RUSTFLAGS CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS
unset RUSTC_WRAPPER RUSTC_WORKSPACE_WRAPPER CARGO_BUILD_TARGET
M35=59c9e2f7168e0210aaf2cb3be0132d14ba29216a
K=14793b836ff8036c233762d366525988ef97bb4a
X=c0d61fb1491a01de53dab57d132568f612535583

extract_revision() {
    mkdir "$w/$1"
    git archive "$2" | tar -xf - -C "$w/$1"
}

prepare_sources() {
    extract_revision M35 "$M35"
    (
        cd "$w/M35"
        sha256sum --quiet -c bench/results/m35/SHA256SUMS
        python3 -B bench/m35_verify.py | cmp - bench/results/m35/decision.json
        python3 -B bench/m35_features.py --check
        python3 -B bench/m35_present.py --check
    )
    git diff --exit-code "$K" "$M35" -- src Cargo.toml Cargo.lock rust-toolchain.toml
    git diff --stat "$X" "$K" -- src Cargo.toml Cargo.lock rust-toolchain.toml
    extract_revision K "$K"
    extract_revision X "$X"
    extract_revision M31 9fb03b34b50f37a59fa9df6ae655dc1e4da36c2c
    extract_revision M32 8017e6ad83f390942edabdb153e258e7c7683c9f
    extract_revision M33 b38f926938f913f8f9e8bdc06c64b85c6d3e1aa6
    mkdir "$out"
    test ! -e "$w/origin"
    cp -R "$w/M35/bench/rust-origin" "$w/origin"
    # M35와 같은 별도 계측 원점만 1.98.0을 사용한다.
    printf '[toolchain]\nchannel = "1.98.0"\nprofile = "minimal"\n' > "$w/origin/rust-toolchain.toml"
    for patch in m17origin m19origin m20origin; do
        (cd "$w/origin" && git apply --no-index "$w/M35/bench/$patch.patch")
    done
    touch "$w/.m36-sources"
}

build_baselines() {
    test -f "$w/.m36-sources"
    for arm in K X; do
        (
            cd "$w/$arm"
            export CARGO_TARGET_DIR=$PWD/target
            cargo build --locked --offline --release
            sha256sum target/release/kubio
        )
    done
    bash bench/build_m22tools.sh
    (
        cd "$w/origin"
        export CARGO_TARGET_DIR="$w/origin20-target"
        cargo build -j3 --locked --offline --release
        sha256sum target/release/rust-origin
    )
    PYTHONPATH=bench python3 -B - <<'PY'
from m8 import openssl, work
folder = work() / "m8-certs"
folder.mkdir(mode=0o700)
openssl(folder)
PY
}

require_diagnosis() {
    python3 -B - "$out" <<'PY'
import json, sys
from pathlib import Path
folder = Path(sys.argv[1])
done = json.loads((folder / "diag.wall.json").read_bytes())
assert done["ok"] and not done["active"] and (folder / "diag.json").is_file()
assert not any(json.loads(f.read_bytes())["active"] for f in folder.glob("*.wall.json"))
PY
}

build_candidate() {
    require_diagnosis
    test ! -e "$out/candidate.patch"
    python3 -B - "$out/candidate.patch" <<'PY'
import hashlib, json, sys
from pathlib import Path
folder = Path("bench/results/m36")
patch = (folder / "candidate.patch").read_bytes()
assert hashlib.sha256(patch).hexdigest() == json.loads((folder / "build.json").read_bytes())["candidate"]
with Path(sys.argv[1]).open("xb") as f:
    f.write(patch)
PY
    for arm in B lean; do
        extract_revision "$arm" "$K"
        (
            cd "$w/$arm"
            git apply --no-index "$out/candidate.patch"
            cmp Cargo.lock "$w/K/Cargo.lock"
            cmp Cargo.toml "$w/K/Cargo.toml"
            export CARGO_TARGET_DIR=$PWD/target
            flags=(--offline --locked)
            if [[ $arm == lean ]]; then
                flags+=(--no-default-features)
            fi
            cargo fmt --all --check
            cargo clippy "${flags[@]}" --workspace --all-targets -- -D warnings
            cargo test "${flags[@]}" --workspace --bins
            cargo test "${flags[@]}" --workspace --test integration --no-run
            cargo build "${flags[@]}" --release
            sha256sum target/release/kubio
        )
    done
    # 중간판끼리만 의존성 출력을 공유한다. 제품 산출물은 매번 새로 생성한다.
    export CARGO_TARGET_DIR="$w/intermediate"
    mkdir "$CARGO_TARGET_DIR"
    for arm in M31 M32 M33; do
        (
            cd "$w/$arm"
            cmp Cargo.lock "$w/K/Cargo.lock"
            cmp Cargo.toml "$w/K/Cargo.toml"
            if [[ $arm != M31 ]]; then
                cargo clean -p kubio --release --offline --locked
            fi
            cargo build --release --locked --offline
            install -Dm755 "$CARGO_TARGET_DIR/release/kubio" target/release/kubio
            sha256sum target/release/kubio
        )
    done
}

freeze_build() {
    require_diagnosis
    # M35 기록 트리에서 제품 입력을 K와 대조한다. 현재 체크아웃은 바꾸지 않는다.
    (cd "$w/M35" && python3 -B "$root/bench/m36_freeze.py" "$out")
    sha256sum "$out/build.json"
}

date -u -Iseconds
case "${1:-}" in
    sources) prepare_sources ;;
    baseline|candidate|freeze)
        rustc -Vv
        [[ $(rustc -V) == 'rustc 1.100.1 '* ]]
        cargo -V
        python3 -V
        go version
        openssl version
        case "$1" in
            baseline) build_baselines ;;
            candidate) build_candidate ;;
            freeze) freeze_build ;;
        esac
        ;;
    *) echo '사용법: bash bench/m36_build.sh {sources|baseline|candidate|freeze}' >&2; exit 2 ;;
esac
date -u -Iseconds
