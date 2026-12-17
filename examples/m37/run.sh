#!/usr/bin/env bash
# Build the held candidate on disk, never patch the live checkout or use dist.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
if [[ $# -gt 1 || ( $# == 1 && $1 != --dry-run ) ]]; then
    echo "usage: bash examples/m37/run.sh [--dry-run]" >&2
    exit 2
fi
unset KUBIO_WORK RUSTUP_TOOLCHAIN PYTHONOPTIMIZE PYTHONPATH SSLKEYLOGFILE RUSTFLAGS CARGO_ENCODED_RUSTFLAGS
source scripts/env.sh
scratch=$KUBIO_WORK
trap 'rm -rf -- "$scratch"' EXIT
proof=$PWD/bench/results/m37
python3 -B - "$proof" <<'PY'
import hashlib, json, sys
from pathlib import Path
p=Path(sys.argv[1])
if hashlib.sha256((p/'candidate.patch').read_bytes()).hexdigest()!=json.loads((p/'build.json').read_bytes())['patch']:
    sys.exit("M37 patch mismatch")
PY
python3 -B examples/m37/demo.py --dry-run > "$scratch/shop.plan.json"
git archive f0a8b3a59d5a13a096a9b9c2ba0ebe22ee5dd9df src Cargo.lock Cargo.toml rust-toolchain.toml | tar -xf - -C "$scratch"
(
    cd "$scratch"
    git apply --no-index "$proof/candidate.patch"
    cargo build --locked --offline --release --quiet
    sha256sum target/release/kubio
)
if [[ ${1:-} == --dry-run ]]; then
    cat "$scratch/shop.plan.json"
else
    python3 -B examples/m37/demo.py "$scratch/shop.json"
fi
