#!/usr/bin/env bash
# Distribution branch only. Same executable for both arms and both widths.
set -euo pipefail
: "${KUBIO_WORK:?source scripts/env.sh first}"
test ! -e "$KUBIO_WORK/m13dist"
test ! -e "$KUBIO_WORK/m13dist.test"
root=$PWD
scratch=$(mktemp -d "$KUBIO_WORK/m13dist.XXXXXXXX")
trap 'rm --recursive --one-file-system -- "$scratch"' EXIT
cp bench/m10load/main{,_test}.go bench/m{12,13}load_test.go bench/m13_dist_test.go "$scratch/"
(
    cd "$scratch"
    for delta in m12load m13load m13_dist; do
        git apply --no-index "$root/bench/$delta.patch"
    done
    export GOPROXY=off GOTOOLCHAIN=local
    test -z "$(gofmt -l *.go)"
    time go build -trimpath -o m13dist main.go
    time go test -trimpath -c -o m13dist.test ./*.go
    time go vet ./*.go
)
mv "$scratch/m13dist" "$scratch/m13dist.test" "$KUBIO_WORK/"
sha256sum "$KUBIO_WORK"/m13dist{,.test} bench/m13_dist.patch
