#!/usr/bin/env bash
# One new directory per phase. Never overwrite a failed attempt.
set -euo pipefail
work=${KUBIO_WORK:?source scripts/env.sh}
phase=${1:?phase}
out=${2:?new absolute output directory}
[[ $out == /* && ( $# == 2 || ( $# == 3 && $3 == --inside ) ) ]]
export KUBIO="$work/new/release/kubio" CADDY=/usr/bin/caddy PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$PWD/bench"
cli="$work/kubio-migrate"
case $phase in
    smoke|lifecycle|defaults|regression) exec bash bench/m24_run.sh "$phase" "$out" ;;
    serial) cap=60 ;;
    overlap) cap=90 ;;
    generations) cap=58 ;;
    http) cap=38 ;;
    contracts) cap=48 ;;
    variants) cap=30 ;;
    negative) cap=28 ;;
    *) exit 64 ;;
esac
if [[ $# == 2 ]]; then
    mkdir "$out"
    exec /usr/bin/time -f %e -o "$out/elapsed" timeout --kill-after=2 "$((cap-2))" bash "$0" "$phase" "$out" --inside
fi
box=$(mktemp -d "$work/m26.XXXXXXXX")
trap 'rm -rf -- "$box"' EXIT
case $phase in
    serial) args=(tests/m26_serial.py --cli "$cli" --kubio "$KUBIO" --caddy "$CADDY") ;;
    overlap) args=(tests/m26_overlap.py --caddy "$CADDY" --kubio "$KUBIO") ;;
    generations) args=(tests/m26_generations.py --kubio "$KUBIO") ;;
    http) args=(tests/m25_http.py --cli "$cli" --caddy "$CADDY" --kubio "$KUBIO") ;;
    # M25's unmodified guard verifies health_method rejection by M24.
    negative) args=(bench/m25_negative.py --old "$work/ancient/release/kubio" --kubio "$KUBIO" --cli "$cli") ;;
    contracts|variants)
        cp -a --parents tests/{m22_sites.py,m22_sites_cases.py,m22_streams.py,tls.py,m23_contracts.py,m23_contract_variants.py,m24_contracts.py,m26_contracts.py} \
            examples/m22/{sites/Caddyfile.in,sites/public,streams/Caddyfile.in} "$box/"
        cd "$box"
        [[ -z $(find . -name '*.toml*' -print -quit) ]]
        unset PYTHONPATH
        args=(tests/m26_contracts.py --cli "$cli" --kubio "$KUBIO")
        if [[ $phase == variants ]]; then args+=(--variants); fi ;;
esac
cmd=(python3 -B "${args[@]}" --output "$out/$phase.json")
"${cmd[@]}" --dry-run > "$box/plan"
"${cmd[@]}" > "$box/result"
echo "$phase OK"
