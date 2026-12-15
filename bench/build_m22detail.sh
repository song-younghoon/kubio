#!/usr/bin/env bash
# Temporary sources only. Neither diagnostic executable is scored.
set -euo pipefail
root=$PWD
w=${KUBIO_WORK:?source scripts/env.sh}
test ! -e "$w/detail"
mkdir -p "$w/detail/go"
cp bench/m10load/main{,_test}.go bench/m{12,13,17,19,20}load_test.go bench/m13_dist_test.go "$w/detail/go/"
(
    cd "$w/detail/go"
    for patch in m12load m13load m13_dist m17load m19load m20load m22load m22detail; do
        git apply --no-index "$root/bench/$patch.patch"
    done
    gofmt -l main.go | grep . && exit 1
    go vet main.go
    go build -trimpath -o "$w/trace-load" main.go
)
mkdir "$w/detail/product"
for arm in B X; do
    src="$w/product"
    if [ "$arm" = B ]; then src="$w/before"; fi
    cp -r "$src"/{src,Cargo.toml,Cargo.lock} "$w/detail/product/"
    (
        cd "$w/detail/product"
        if [ "$arm" = B ]; then
            sha256sum --quiet -c "$root/bench/results/m21/B.sha256"
        else
            diff -r src "$root/src"
        fi
        git apply --no-index --unidiff-zero "$root/bench/m22detail-server.patch"
        cargo fmt -- --check
        export CARGO_TARGET_DIR="$w/detail/target"
        cargo build --release --locked --offline
        cp "$CARGO_TARGET_DIR/release/kubio" "$w/trace-$arm"
    )
done
sha256sum "$w"/trace-*

