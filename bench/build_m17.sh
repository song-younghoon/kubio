#!/usr/bin/env bash
set -euo pipefail
root=${KUBIO_WORK:?source scripts/env.sh}
arm=${1:?A, B or C}
[[ $arm == A || $arm == B || $arm == C ]]
test ! -e "$root/${arm}17"
cd "$root/$arm"
time cargo build --release --locked
cp "$KUBIO" "$root/${arm}17"
time cargo rustc --release --locked -- -C "link-arg=-Wl,-Map,$root/${arm}17.map"
cmp "$KUBIO" "$root/${arm}17"
sha256sum "$root/${arm}17"{,.map}
time cargo fmt --all -- --check
time cargo clippy --locked --workspace --all-targets -- -D warnings
time cargo test --locked --bin kubio
