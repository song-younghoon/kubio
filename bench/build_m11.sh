#!/usr/bin/env bash
# Run from the repository root after source scripts/env.sh.
set -euo pipefail
: "${KUBIO_WORK:?source scripts/env.sh first}"
for binary in score11 diag11; do
    if [[ -e "$KUBIO_WORK/$binary" ]]; then
        echo "$binary already exists. Use a fresh KUBIO_WORK." >&2
        exit 1
    fi
done
root=$PWD
scratch=$(mktemp -d "$KUBIO_WORK/identity-build.XXXXXXXX")
trap 'rm --recursive --one-file-system -- "$scratch"' EXIT
cp -r Cargo.toml Cargo.lock src "$scratch/"
cp bench/m11_identity.rs "$scratch/src/"
(
    cd "$scratch"
    export CARGO_TARGET_DIR="$scratch/target" RUSTFLAGS="--cfg tokio_unstable"
    git apply --no-index "$root/bench/m11_identity.patch"
    # The score binary has no HTTP instrumentation.
    cmp src/server.rs "$root/src/server.rs"
    time cargo build --locked --release
    cp "$CARGO_TARGET_DIR/release/kubio" "$scratch/score11"
    # Reuse the M10 handler and shutdown counters only for separate trials.
    git apply --no-index --exclude=src/main.rs "$root/bench/m10_workers.patch"
    time cargo build --locked --release --features m11-track
    cp "$CARGO_TARGET_DIR/release/kubio" "$scratch/diag11"
)
mv "$scratch/score11" "$scratch/diag11" "$KUBIO_WORK/"
sha256sum "$KUBIO_WORK/score11" "$KUBIO_WORK/diag11" \
    bench/m11_identity.patch bench/m11_identity.rs bench/m10_workers.patch
