#!/usr/bin/env bash
# Run from the repository root after sourcing scripts/env.sh.
# Keep tokio_unstable, instrumentation, and linker map out of production builds.
set -euo pipefail
: "${KUBIO_WORK:?source scripts/env.sh first}"
for file in diag diag.map; do
    if [[ -e "$KUBIO_WORK/$file" ]]; then
        echo "Use a clean KUBIO_WORK, $file already exists" >&2
        exit 1
    fi
done
root=$(pwd)
scratch=$(mktemp -d "$KUBIO_WORK/diagnostic.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT
cp -r Cargo.toml Cargo.lock src "$scratch/"
(
    cd "$scratch"
    git apply --no-index "$root/bench/m9_instrument.patch"
    export CARGO_TARGET_DIR="$scratch/target" RUSTFLAGS="--cfg tokio_unstable"
    cargo rustc --release --locked -- -C "link-arg=-Wl,-Map,$scratch/diag.map"
)
mv "$scratch/target/release/kubio" "$KUBIO_WORK/diag"
mv "$scratch/diag.map" "$KUBIO_WORK/diag.map"
sha256sum "$KUBIO_WORK/diag" "$KUBIO_WORK/diag.map"
