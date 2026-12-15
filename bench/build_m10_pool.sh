#!/usr/bin/env bash
# Both scored arms use exactly the same binary. Only the client construction differs.
set -euo pipefail
: "${KUBIO_WORK:?source scripts/env.sh first}"
root=$PWD
scratch=$(mktemp -d "$KUBIO_WORK/pool-build.XXXXXXXX")
trap 'rm --recursive --one-file-system -- "$scratch"' EXIT
for name in pools pools-workers; do
    test ! -e "$KUBIO_WORK/$name"
done
cp -r Cargo.toml Cargo.lock src "$scratch/"
cd "$scratch"
export CARGO_TARGET_DIR="$scratch/target" RUSTFLAGS="--cfg tokio_unstable"
git apply --no-index "$root/bench/m10_pool.patch"
cargo build --locked --release
cp "$CARGO_TARGET_DIR/release/kubio" "$KUBIO_WORK/pools"
git apply --no-index "$root/bench/m10_workers.patch"
git apply --no-index "$root/bench/m10_picks.patch"
cargo build --locked --release
cp "$CARGO_TARGET_DIR/release/kubio" "$KUBIO_WORK/pools-workers"
sha256sum "$KUBIO_WORK/pools" "$KUBIO_WORK/pools-workers"
