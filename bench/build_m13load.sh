#!/usr/bin/env bash
# Run at the repository root after source scripts/env.sh. Tests are run in L1.
set -euo pipefail
: "${KUBIO_WORK:?source scripts/env.sh first}"
for binary in m13load m13load.test; do
    if [[ -e "$KUBIO_WORK/$binary" ]]; then
        echo "$binary already exists. Use a fresh KUBIO_WORK." >&2
        exit 1
    fi
done
root=$PWD
scratch=$(mktemp -d "$KUBIO_WORK/m13load-build.XXXXXXXX")
trap 'rm --recursive --one-file-system -- "$scratch"' EXIT
cp bench/m10load/main{,_test}.go bench/m{12,13}load_test.go "$scratch/"
(
    cd "$scratch"
    git apply --no-index "$root/bench/m12load.patch"
    git apply --no-index "$root/bench/m13load.patch"
    export GOPROXY=off GOTOOLCHAIN=local
    go version
    test -z "$(gofmt -l *.go)"
    time go build -trimpath -o m13load main.go
    time go test -trimpath -c -o m13load.test ./*.go
    time go vet ./*.go
)
mv "$scratch/m13load" "$scratch/m13load.test" "$KUBIO_WORK/"
sha256sum "$KUBIO_WORK"/m13load{,.test} bench/m10load/main{,_test}.go \
    bench/build_m13load.sh bench/m{12,13}load.patch bench/m{12,13}load_test.go
