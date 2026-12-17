#!/usr/bin/env bash
# Standalone synthetic clock and memory test. No sockets or product target.
set -euo pipefail
root=${KUBIO_WORK:?}
mkdir -p "$root/table"
mkdir "$root/table/src"
cp "$root/N/"{Cargo.toml,Cargo.lock,rust-toolchain.toml} "$root/table/"
cp bench/m37_table.rs "$root/table/src/main.rs"
cp "$root/N/src/client/bucket.rs" "$root/table/src/bucket.rs"
cat >> "$root/table/src/bucket.rs" <<'RUST'
impl Limit {
    pub(crate) fn virtual_take(&self, ip: IpAddr, ns:u128) -> Result<(), super::Reject> {
        self.state.lock().unwrap().take(&self.spec,ip,ns)
    }
}
RUST
cd "$root/table"
export CARGO_TARGET_DIR=$PWD/target
cargo run --release --locked --offline
