#!/usr/bin/env bash
set -euo pipefail
root=${KUBIO_WORK:?source scripts/env.sh}
arm=${1:?A or B}
[[ $arm == A || $arm == B ]]
test ! -e "$root/${arm}15"
cd "$root/$arm"
time cargo build --release --locked
cp "$KUBIO" "$root/${arm}15"
time cargo rustc --release --locked -- -C "link-arg=-Wl,-Map,$root/${arm}15.map"
cmp "$KUBIO" "$root/${arm}15"
sha256sum "$root/${arm}15"{,.map}
time cargo fmt --all -- --check
time cargo clippy --locked --workspace --all-targets -- -D warnings
time cargo test --locked --bin kubio
