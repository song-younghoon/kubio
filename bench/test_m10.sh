#!/usr/bin/env bash
set -euo pipefail
echo 'L1 M10 and earlier harness regression tests including cleanup ~16s, limit 30s'
echo '"$KUBIO_WORK/m10load.test" -test.v'
bench/smoke.sh harness --dry-run
if [[ ${1:-} == --dry-run ]]; then exit 0; fi
if [[ $# != 0 ]]; then exit 2; fi
time timeout --kill-after=2s 27s bash -ec '"$KUBIO_WORK/m10load.test" -test.v && bench/smoke.sh harness'
