#!/usr/bin/env bash
# Build only. No listeners, scoring, deployments or remote fetches.
set -euo pipefail
umask 077
: "${KUBIO_WORK:?source scripts/env.sh first}"
w=$KUBIO_WORK
base=f0a8b3a59d5a13a096a9b9c2ba0ebe22ee5dd9df
K=14793b836ff8036c233762d366525988ef97bb4a
here=$PWD
[[ $(rustc -V) == 'rustc 1.100.1 '* ]]
for var in RUSTFLAGS CARGO_ENCODED_RUSTFLAGS RUSTC_WRAPPER RUSTC_WORKSPACE_WRAPPER CARGO_BUILD_TARGET CARGO_BUILD_RUSTFLAGS CARGO_PROFILE_RELEASE_LTO CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS; do
    test -z "${!var:-}" || { echo "unset $var" >&2; exit 2; }
done
mkdir "$w"/{K,N,lean,origin,m8-certs}
git archive "$K" | tar -xf - -C "$w/K"
git archive "$base" | tar -xf - -C "$w/N"
if test -f bench/results/m37/candidate.patch; then
    (cd "$w/N" && git apply --no-index "$here/bench/results/m37/candidate.patch")
else
    cp -r src "$w/N/"
fi
cp -r "$w/N/"{Cargo.toml,Cargo.lock,rust-toolchain.toml,src,tests} "$w/lean/"
for variant in K N lean; do
    (
        cd "$w/$variant"
        export CARGO_TARGET_DIR=$PWD/target
        flags=(--offline --locked)
        if [[ $variant == lean ]]; then flags+=(--no-default-features); fi
        if [[ $variant != K ]]; then
            cargo fmt --all --check
            cargo clippy "${flags[@]}" --workspace --all-targets -- -D warnings
            cargo test "${flags[@]}" --workspace --bins
            cargo test "${flags[@]}" --workspace --test integration --no-run
        fi
        cargo build "${flags[@]}" --release
        sha256sum target/release/kubio
    )
done
bash bench/build_m22tools.sh
python3 -B bench/m37_perf.py --build-driver
cp -r "$w/N/bench/rust-origin/." "$w/origin/"
(
    cd "$w/origin"
    for patch in m17origin m19origin m20origin; do
        git apply --no-index "$here/bench/$patch.patch"
    done
    CARGO_TARGET_DIR="$w/origin20-target" cargo +1.98.0 build -j3 --locked --offline --release
    sha256sum "$w/origin20-target/release/rust-origin"
)
PYTHONPATH=bench python3 -B - <<'PY'
from m8 import openssl, work
openssl(work()/"m8-certs")
PY
