# Source from the repository root. Keep the shared shell's other build settings intact.
if [[ -z ${TMPDIR:-} || ! -d $TMPDIR ]] || [[ $(stat -f -c %T "$TMPDIR") == tmpfs ]]; then
    export TMPDIR="$HOME/.codex/tmp/storage"
    mkdir -p "$TMPDIR"
fi
if [[ -z ${KUBIO_WORK:-} ]]; then
    KUBIO_WORK=$(mktemp -d "$TMPDIR/kubio.XXXXXXXX")
    export KUBIO_WORK
fi
export CARGO_TARGET_DIR="$KUBIO_WORK/target"
export KUBIO="$CARGO_TARGET_DIR/release/kubio"
export GOCACHE="$KUBIO_WORK/gocache"
export GOTMPDIR="$KUBIO_WORK"
