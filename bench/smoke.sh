#!/usr/bin/env bash
# Use prebuilt artifacts to keep compilation outside the 30 second budget.
set -eu
case "${1:-}" in
    harness) checks=('"$KUBIO_WORK/load.test" -test.v' "python3 -B -m unittest discover -s bench -p 'test_*.py'") ;;
    proxy) checks=('"$KUBIO_WORK/unit.test"' 'python3 -B tests/proxy.py' 'python3 -B tests/proxy_grpc.py' 'python3 -B tests/reload.py') ;;
    *) echo "usage: $0 harness|proxy [--dry-run]" >&2; exit 2 ;;
esac
printf 'L1 smoke, %d suites, estimated %ss with cleanup, hard limit 30s\n' "${#checks[@]}" "$((5 * ${#checks[@]} + 4))"
printf '  %s\n' "${checks[@]}"
if [[ ${2:-} == --dry-run ]]; then exit 0; fi
if [[ $# != 1 ]]; then exit 2; fi
time timeout --kill-after=2s 27s bash -ec 'for cmd; do bash -ec "$cmd"; done' bash "${checks[@]}"
