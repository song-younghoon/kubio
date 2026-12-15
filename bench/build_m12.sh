#!/usr/bin/env bash
# Run from the repository root after source scripts/env.sh. The temporary
# source tree and the reusable target below are isolated from product builds.
set -euo pipefail
: "${KUBIO_WORK:?source scripts/env.sh first}"
for binary in score12 diag12; do
    if [[ -e "$KUBIO_WORK/$binary" ]]; then
        echo "$binary exists. Use a fresh KUBIO_WORK." >&2
        exit 1
    fi
done
root=$PWD
scratch=$(mktemp -d "$KUBIO_WORK/m12-build.XXXXXXXX")
trap 'rm --recursive --one-file-system -- "$scratch"' EXIT
cp -r Cargo.toml Cargo.lock src "$scratch/"
cp bench/m12_runtime.rs "$scratch/src/"
(
    cd "$scratch"
    export CARGO_TARGET_DIR="$KUBIO_WORK/m12-target" RUSTFLAGS="--cfg tokio_unstable"
    git apply --no-index "$root/bench/m12_runtime.patch"
    cmp src/server.rs "$root/src/server.rs"
    cmp src/proxy/transport.rs "$root/src/proxy/transport.rs"
    time cargo build --release --locked
    cp "$CARGO_TARGET_DIR/release/kubio" "$scratch/score12"

    # Only the short ownership probes build data-path instrumentation.
    cp "$root/bench/m12_diag.rs" src/
    git apply --no-index "$root/bench/m12_diag.patch"
    time cargo build --release --locked --features m12-track
    cp "$CARGO_TARGET_DIR/release/kubio" "$scratch/diag12"
)
mv "$scratch/score12" "$scratch/diag12" "$KUBIO_WORK/"
sha256sum "$KUBIO_WORK/score12" "$KUBIO_WORK/diag12" \
    bench/build_m12.sh bench/m12_{runtime,diag}.{rs,patch}
