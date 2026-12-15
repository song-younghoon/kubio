#!/usr/bin/env bash
# From the repository root. A new directory per invocation includes dry run and cleanup.
set -euo pipefail
work=${KUBIO_WORK:?source scripts/env.sh and prepare the M24 binaries}
phase=${1:?smoke, contracts, variants, defaults, deadline, lifecycle, negative or regression}
out=${2:?absolute path of new directory}
[[ $out == /* && ( $# == 2 || ( $# == 3 && $3 == --inside ) ) ]]
export KUBIO="$work/new/release/kubio" KUBIO_LEAN="$work/lean/release/kubio"
export CADDY=/usr/bin/caddy PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD/bench"
cli="$work/kubio-migrate"
old="$work/old/release/kubio"
case "$phase" in
    smoke) cap=30; estimate=24 ;;
    contracts) cap=90; estimate=45 ;;
    variants) cap=30; estimate=26 ;;
    deadline) cap=60; estimate=46 ;;
    defaults) cap=24; estimate=16 ;;
    lifecycle) cap=35; estimate=22 ;;
    negative) cap=20; estimate=14 ;;
    regression) cap=50; estimate=33 ;;
    *) exit 64 ;;
esac
if [[ $# == 2 ]]; then
    mkdir "$out"
    exec /usr/bin/time -f %e -o "$out/elapsed" timeout --kill-after=2 "$((cap-2))" bash "$0" "$phase" "$out" --inside
fi
box=$(mktemp -d "$work/m24.XXXXXXXX")
trap 'rm -rf -- "$box"' EXIT
printf '{"phase":"%s","cap_s":%s,"estimate_s":%s,"warmup_s":0}\n' "$phase" "$cap" "$estimate" > "$out/budget.json"
plan_and_run_m24() {
    local name=$1
    shift
    local cmd=(python3 -B "$@" --output "$out/$name.json")
    "${cmd[@]}" --dry-run > "$box/$name.dry"
    "${cmd[@]}" > "$box/$name.log"
    echo "$name OK"
}
case "$phase" in
    contracts|variants)
        cp -a --parents tests/{m22_sites.py,m22_sites_cases.py,m22_streams.py,tls.py,m23_contracts.py,m23_contract_variants.py,m24_contracts.py} \
          examples/m22/{sites/Caddyfile.in,sites/public,streams/Caddyfile.in} "$box/"
        cd "$box"
        [[ -z $(find . -name '*.toml*' -print -quit) ]]
        unset PYTHONPATH
        args=()
        if [[ $phase == variants ]]; then args=(--variants); fi
        plan_and_run_m24 "$phase" tests/m24_contracts.py --cli "$cli" --kubio "$KUBIO" "${args[@]}"
        ;;
    deadline) plan_and_run_m24 deadline tests/m24_deadline.py --caddy "$CADDY" --kubio "$KUBIO" ;;
    defaults) plan_and_run_m24 defaults tests/m24_defaults.py --cli "$cli" --caddy "$CADDY" --kubio "$KUBIO" ;;
    lifecycle) plan_and_run_m24 lifecycle tests/m24_lifecycle.py --old "$old" --kubio "$KUBIO" ;;
    negative) plan_and_run_m24 negative bench/m24_negative.py --cli "$cli" --old "$old" --kubio "$KUBIO" ;;
    regression)
        for name in rehearsal edges mux drain; do
            plan_and_run_m24 "$name" "tests/m21_$name.py"
        done
        for name in proxy reload; do
            python3 -B "tests/$name.py" > "$box/$name.log" 2>&1
            echo "$name OK" >> "$out/checks.log"
        done
        ;;
    smoke)
        for arm in new lean; do
            args=()
            if [[ $arm == lean ]]; then args=(--no-default-features); fi
            cmd=(cargo test --offline --workspace --locked --target-dir "$work/$arm" "${args[@]}")
            "${cmd[@]}" --no-run >"$box/build.log" 2>&1
            "${cmd[@]}" >"$box/cargo.log" 2>&1
            grep '^test result:' "$box/cargo.log" >> "$out/checks.log"
        done
        for name in m22_config core docs files tls http3 proxy_grpc; do
            args=()
            if [[ $name == tls ]]; then args=(--h2); fi
            python3 -B "tests/$name.py" "${args[@]}" > "$box/$name.log" 2>&1
            echo "$name OK" >> "$out/checks.log"
        done
        ;;
esac
echo passed > "$out/status"
