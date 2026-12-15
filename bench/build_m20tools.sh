#!/usr/bin/env bash
# Compile the scoring tools outside the checkout and outside all product targets.
set -euo pipefail
: "${KUBIO_WORK:?source scripts/env.sh first}"
test ! -e "$KUBIO_WORK/m20load"
test ! -e "$KUBIO_WORK/m20load.test"
root=$PWD
scratch=$(mktemp -d "$KUBIO_WORK/m20load.XXXXXXXX")
trap 'rm --recursive --one-file-system -- "$scratch"' EXIT
cp bench/m10load/main{,_test}.go bench/m{12,13,17,19,20}load_test.go bench/m13_dist_test.go "$scratch/"
(
    cd "$scratch"
    for delta in m12load m13load m13_dist m17load m19load m20load; do
        git apply --no-index "$root/bench/$delta.patch"
    done
    export GOPROXY=off GOTOOLCHAIN=local
    test -z "$(gofmt -l *.go)"
    time go build -trimpath -o m20load main.go
    time go test -trimpath -c -o m20load.test ./*.go
    time go vet ./*.go
    ./m20load.test -test.v
)
cp -r bench/rust-origin "$scratch/origin"
(
    cd "$scratch/origin"
    git apply --no-index "$root/bench/m17origin.patch"
    git apply --no-index "$root/bench/m19origin.patch"
    git apply --no-index "$root/bench/m20origin.patch"
    export CARGO_TARGET_DIR="$KUBIO_WORK/origin20-target"
    time cargo fmt -- --check
    time cargo build --release --locked
    time cargo clippy --locked --all-targets -- -D warnings
)
mv "$scratch/m20load" "$scratch/m20load.test" "$KUBIO_WORK/"
sha256sum "$KUBIO_WORK"/m20load{,.test} "$KUBIO_WORK/origin20-target/release/rust-origin"
