#!/usr/bin/env bash
# Run from the repository root after source scripts/env.sh.
set -euo pipefail
: "${KUBIO_WORK:?source scripts/env.sh first}"
for binary in m12load m12load.test; do
    if [[ -e "$KUBIO_WORK/$binary" ]]; then
        echo "$binary already exists. Use a fresh KUBIO_WORK." >&2
        exit 1
    fi
done
root=$PWD
scratch=$(mktemp -d "$KUBIO_WORK/m12load-build.XXXXXXXX")
trap 'rm --recursive --one-file-system -- "$scratch"' EXIT
cp bench/m10load/main{,_test}.go bench/m12load_test.go "$scratch/"
(
    cd "$scratch"
    git apply --no-index "$root/bench/m12load.patch"
    export GOPROXY=off GOTOOLCHAIN=local
    go version
    test -z "$(gofmt -l *.go)"
    time go build -trimpath -o m12load main.go
    time go test -trimpath -c -o m12load.test ./*.go
    time go vet ./*.go
)
mv "$scratch/m12load" "$scratch/m12load.test" "$KUBIO_WORK/"
sha256sum "$KUBIO_WORK"/m12load{,.test} bench/m10load/main{,_test}.go \
    bench/build_m12load.sh bench/m12load.patch bench/m12load_test.go
