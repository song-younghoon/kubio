#!/usr/bin/env bash
# From repository root after source scripts/env.sh. Keep instrumentation
# and tokio_unstable completely separate from scored release artifacts.
set -euo pipefail
: "${KUBIO_WORK:?source scripts/env.sh first}"
if [[ -e "$KUBIO_WORK/workers" ]]; then
    echo "Use a fresh KUBIO_WORK, workers already exists" >&2
    exit 1
fi
root=$PWD
scratch=$(mktemp -d "$KUBIO_WORK/worker-build.XXXXXXXX")
trap 'rm --recursive --one-file-system -- "$scratch"' EXIT
cp -r Cargo.toml Cargo.lock src "$scratch/"
(
    cd "$scratch"
    git apply --no-index "$root/bench/m10_workers.patch"
    export CARGO_TARGET_DIR="$scratch/target" RUSTFLAGS="--cfg tokio_unstable"
    cargo build --release --locked
)
mv "$scratch/target/release/kubio" "$KUBIO_WORK/workers"
sha256sum "$KUBIO_WORK/workers" bench/m10_workers.patch
