#!/usr/bin/env bash
# Distribution branch only. Same executable for both arms and both widths.
set -euo pipefail
: "${KUBIO_WORK:?source scripts/env.sh first}"
test ! -e "$KUBIO_WORK/m17load"
test ! -e "$KUBIO_WORK/m17load.test"
root=$PWD
scratch=$(mktemp -d "$KUBIO_WORK/m17load.XXXXXXXX")
trap 'rm --recursive --one-file-system -- "$scratch"' EXIT
cp bench/m10load/main{,_test}.go bench/m{12,13}load_test.go bench/m13_dist_test.go bench/m17load_test.go "$scratch/"
(
    cd "$scratch"
    for delta in m12load m13load m13_dist m17load; do
        git apply --no-index "$root/bench/$delta.patch"
    done
    export GOPROXY=off GOTOOLCHAIN=local
    test -z "$(gofmt -l *.go)"
    time go build -trimpath -o m17load main.go
    time go test -trimpath -c -o m17load.test ./*.go
    time go vet ./*.go
)
mv "$scratch/m17load" "$scratch/m17load.test" "$KUBIO_WORK/"
sha256sum "$KUBIO_WORK"/m17load{,.test} bench/m13_dist.patch
cp -r bench/rust-origin "$scratch/origin"
(
    cd "$scratch/origin"
    git apply --no-index "$root/bench/m17origin.patch"
    export CARGO_TARGET_DIR="$KUBIO_WORK/origin-target"
    time cargo fmt -- --check
    time cargo build --release --locked
    time cargo clippy --locked --all-targets -- -D warnings
)
"$KUBIO_WORK/m17load.test" -test.v
cp bench/m8_alloc.c "$scratch"
(
    cd "$scratch"
    git apply --no-index "$root/bench/m15_alloc.patch"
    time cc -shared -O2 -fPIC -Wall -Werror m8_alloc.c -o "$KUBIO_WORK/counters.so"
)
