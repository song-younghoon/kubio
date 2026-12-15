#!/usr/bin/env bash
# Linux diagnostic only. Source scripts/env.sh in the repository root first.
# Apply M14 only to the M13 temporary tree. No changes to the product.
set -euo pipefail
: "${KUBIO_WORK:?source scripts/env.sh first}"
for binary in score14 diag14; do
    if [[ -e "$KUBIO_WORK/$binary" ]]; then
        echo "$binary exists. Use a fresh KUBIO_WORK." >&2
        exit 1
    fi
done
root=$PWD
scratch=$(mktemp -d "$KUBIO_WORK/m14-build.XXXXXXXX")
trap 'rm --recursive --one-file-system -- "$scratch"' EXIT
cp -r Cargo.toml Cargo.lock src "$scratch/"
cp bench/m12_{runtime,diag}.rs "$scratch/src/"
cp bench/m14.rs "$scratch/src/"
(
    cd "$scratch"
    export CARGO_TARGET_DIR="$KUBIO_WORK/m14-target" RUSTFLAGS="--cfg tokio_unstable"
    git apply --no-index "$root/bench/m12_runtime.patch"
    git apply --no-index "$root/bench/m13_runtime.patch"
    git apply --no-index "$root/bench/m14_runtime.patch"
    cmp src/server.rs "$root/src/server.rs"
    cmp src/proxy/transport.rs "$root/src/proxy/transport.rs"
    time cargo fmt --all -- --check
    time cargo clippy --release --locked -- -D warnings
    time cargo build --release --locked
    cp "$CARGO_TARGET_DIR/release/kubio" score14

    # Enable the heavy per-socket ownership and overlap probes separately.
    git apply --no-index "$root/bench/m12_diag.patch"
    git apply --no-index "$root/bench/m13_diag.patch"
    time cargo fmt --all -- --check
    time cargo clippy --release --locked --features m12-track -- -D warnings
    time cargo build --release --locked --features m12-track
    cp "$CARGO_TARGET_DIR/release/kubio" diag14
)
mv "$scratch/score14" "$scratch/diag14" "$KUBIO_WORK/"
sha256sum "$KUBIO_WORK/score14" "$KUBIO_WORK/diag14" bench/build_m14.sh \
    bench/m12_{runtime,diag}.{rs,patch} bench/m13_{runtime,diag}.patch bench/m14.rs bench/m14_runtime.patch
