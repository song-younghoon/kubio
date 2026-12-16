#!/usr/bin/env bash
# Run one fresh phase, retaining even failed attempts in the cumulative ledger.
set -euo pipefail
work=${KUBIO_WORK:?source scripts/env.sh}
phase=${1:?phase}
root=${2:?absolute result root}
dir="$root/${3:-$phase}"
[[ "$root" == /* && "${3:-$phase}" =~ ^[a-z0-9_-]+$ ]]
export KUBIO="$work/new/release/kubio" CADDY=/usr/bin/caddy PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$PWD/bench"
cli="$work/kubio-migrate"
if [[ $# -lt 4 ]]; then
    [[ ! -e "$dir" ]]
    if find "$root" -name elapsed -empty -print -quit | grep -q .; then
        echo "An unfinished phase exists. Record its elapsed time before continuing." >&2
        exit 1
    fi
    remaining=$(python3 -B -c 'import sys,pathlib
print(int(325-sum(float(p.read_text().splitlines()[-1]) for p in pathlib.Path(sys.argv[1]).rglob("elapsed"))))' "$root")
    (( remaining > 0 ))
    case "$phase" in
        smoke|regression|http|negative|serial)
            exec timeout --kill-after=2 "$remaining" bash bench/m26_run.sh "$phase" "$dir" ;;
        native|variants|selection) cap=30 ;;
        contracts) cap=50 ;;
        https) cap=100 ;;
        guards) cap=40 ;;
        preflight) cap=8 ;;
        shared) cap=10 ;;
        *) exit 64 ;;
    esac
    (( cap <= remaining )) || cap=$remaining
    mkdir "$dir"
    exec /usr/bin/time -f %e -o "$dir/elapsed" timeout --kill-after=2 "$cap" bash "$0" "$phase" "$root" "${3:-$phase}" inside
fi
box=$(mktemp -d "$work/m27.XXXXXXXX")
trap 'rm -rf -- "$box"' EXIT
name=$phase
case $phase in
    native) args=(tests/m27_native.py) ;;
    preflight) name=reference; args=(tests/m27_reference.py) ;;
    shared) args=(tests/m27_shared.py --cli "$cli" --kubio "$KUBIO" --caddy "$CADDY") ;;
    https) name=auth; args=(tests/m27_https.py --cli "$cli" --kubio "$KUBIO" --caddy "$CADDY") ;;
    guards) args=(bench/m27_guards.py --cli "$cli" --kubio "$KUBIO" --old "$work/base/release/kubio") ;;
    selection) args=(bench/m26_selection.py --cli "$cli" --kubio "$KUBIO" --old "$work/old/release/kubio") ;;
    contracts|variants)
        cp -a --parents tests/{m22_sites.py,m22_sites_cases.py,m22_streams.py,tls.py,m23_contracts.py,m23_contract_variants.py,m24_contracts.py,m27_contracts.py} \
           examples/m22/{sites/Caddyfile.in,sites/public,streams/Caddyfile.in} "$box/"
        cd "$box"
        [[ -z $(find . -name '*.toml*' -print -quit) ]]
        unset PYTHONPATH
        args=(tests/m27_contracts.py --cli "$cli" --kubio "$KUBIO")
        if [[ $phase == variants ]]; then args+=(--variants); fi ;;
esac
cmd=(python3 -B "${args[@]}" --output "$dir/$name.json")
"${cmd[@]}" --dry-run >"$box/plan"
"${cmd[@]}" >"$box/out"
echo "$phase OK"
