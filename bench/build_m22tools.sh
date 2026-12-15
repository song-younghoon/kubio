#!/usr/bin/env bash
# Compile the scoring tools outside the checkout and outside all product targets.
set -euo pipefail
: "${KUBIO_WORK:?source scripts/env.sh first}"
test ! -e "$KUBIO_WORK/m22load"
test ! -e "$KUBIO_WORK/m22load.test"
root=$PWD
scratch=$(mktemp -d "$KUBIO_WORK/m22load.XXXXXXXX")
trap 'rm --recursive --one-file-system -- "$scratch"' EXIT
cp bench/m10load/main{,_test}.go bench/m{12,13,17,19,20,22}load_test.go bench/m13_dist_test.go "$scratch/"
(
    cd "$scratch"
    for delta in m12load m13load m13_dist m17load m19load m20load m22load; do
        git apply --no-index "$root/bench/$delta.patch"
    done
    export GOPROXY=off GOTOOLCHAIN=local
    test -z "$(gofmt -l *.go)"
    time go build -trimpath -o m22load main.go
    time go test -trimpath -c -o m22load.test ./*.go
    time go vet ./*.go
    ./m22load.test -test.v
)
mv "$scratch/m22load" "$scratch/m22load.test" "$KUBIO_WORK/"
sha256sum "$KUBIO_WORK"/m22load{,.test}
