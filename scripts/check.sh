#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source scripts/env.sh
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
cargo clippy --workspace --all-targets --no-default-features --locked -- -D warnings
cargo test --workspace --no-default-features --locked
cargo build --release --no-default-features --locked
export KUBIO_LEAN="$KUBIO_WORK/kubio-lean"
cp "$KUBIO" "$KUBIO_LEAN"
cargo build --release --locked
wc -c "$KUBIO" "$KUBIO_LEAN"
python3 tests/core.py
python3 tests/files.py
python3 tests/proxy.py
python3 tests/tls.py --h2 "$@"
python3 tests/proxy_grpc.py
python3 tests/reload.py
python3 tests/http3.py
python3 tests/docs.py
