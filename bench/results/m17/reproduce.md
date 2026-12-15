# M17 재현 절차

[판정과 저장본 검산](../../M17.md) · [단계별 기록](../../../docs/verification/m17-linux-x86_64.txt)

아래 명령은 신규 시험용이다. 당시 M16 반영 소스와 잠금 파일이 있는 저장소 루트에서 시작한다. 디스크 TMPDIR, Linux 사용자 systemd scope와 cgroup v2, 분리 가능한 물리 코어 6개, stable Rust, Go, C 컴파일러, uv, zstd, OpenSSL, Caddy가 필요하다. Caddy는 기존 환경 기록기와 예제 검사에서만 사용한다. 로컬 서비스와 임시 인증서를 직접 만든다. 다른 부하나 빌드를 동시에 실행하지 않는다.

## 준비

```bash
set -euo pipefail
unset KUBIO_WORK
source scripts/env.sh
export CARGO_HOME="$KUBIO_WORK/cargo" UV_CACHE_DIR="$KUBIO_WORK/uv-cache"
export PYTHONDONTWRITEBYTECODE=1 CADDY=/usr/bin/caddy
out=$(mktemp -d "$KUBIO_WORK/results.XXXXXXXX")
saved="$PWD/bench/results/m17"
(cd "$saved" && sha256sum --quiet -c SHA256SUMS)
uv venv --python 3.13 "$KUBIO_WORK/venv"
uv pip install --python "$KUBIO_WORK/venv/bin/python" -r tests/requirements.txt
export PATH="$KUBIO_WORK/venv/bin:$PATH"
python3 -B bench/m17_verify.py | cmp - "$saved/retained.json"
python3 -B bench/m17_history.py > "$out/history.json"
mkdir "$KUBIO_WORK"/{A,B}
for arm in A B; do cp -r Cargo.toml Cargo.lock src "$KUBIO_WORK/$arm/"; done
time bash bench/build_m17.sh A
time bash bench/build_m17tools.sh
PYTHONPATH=bench python3 -B - <<'PY'
from m8 import openssl, work
certs = work()/'m8-certs'
certs.mkdir(mode=0o700)
openssl(certs)
PY
time python3 -B bench/m17_probe.py A
```

## 진단과 교차 측정

아래 함수는 단계별 원본과 사전 계획을 새 디렉터리에만 쓴다. 내부 상한과 외부 강제 종료 시간을 함께 제한한다. 준비와 검산은 부하 밖에서 한다. 중단 시 이미 사용한 시간도 차감하고 같은 전체 단계를 반복하지 않는다.

```bash
kubio_m17_cycle() {
    local phase="$1" bound="$2"
    local -a cmd=(python3 -B bench/m17.py --phase "$phase" --output "$out/$phase.json")
    "${cmd[@]}" --dry-run
    { time timeout --kill-after=1s "${bound}s" "${cmd[@]}"; } 2>&1 | tee "$out/$phase.log"
    python3 -B bench/m17_report.py "$out/$phase.json" > "$out/$phase-summary.json"
}
kubio_m17_cycle diag-a 29
cp "$saved/candidate.patch" "$out/"
PYTHONPATH=bench python3 -B - "$out" <<'PY'
import json, sys
from pathlib import Path
from experiment import digest
d = Path(sys.argv[1])
plan = dict(inputs={k:digest(d/k) for k in ('history.json','diag-a.json')},
            replication='Repeat the M17 integrated C/I/M candidate',
            candidate=digest(d/'candidate.patch'))
(d/'design.json').write_text(json.dumps(plan, indent=2))
PY
(cd "$KUBIO_WORK/B" && git apply --no-index "$out/candidate.patch")
time bash bench/build_m17.sh B
cargo check --locked --no-default-features --manifest-path "$KUBIO_WORK/B/Cargo.toml"
time python3 -B bench/m17_probe.py B
kubio_m17_cycle diag-b 29
kubio_m17_cycle smoke 29
kubio_m17_cycle primary 149
if python3 -B -c 'import json,sys; sys.exit(json.load(open(sys.argv[1]))["next"] != ["follow"])' "$out/primary-summary.json"; then
    kubio_m17_cycle follow 89
    python3 -B bench/m17_samples.py "$out"/{primary,follow}.json > "$out/samples.csv"
fi
```

통합 후보 대신 분할 패치를 재현하려면 새 B 복사본에서 `transport.patch`, `checkout.patch` 순서로 적용한다. `m17_verify.py`는 통합 패치와 두 분할 패치의 결과를 대조한다. 원본은 기준선에 반영하지 않는다. 후속을 실행하면 분리 실험은 금지된다. 새 주 실험의 유효한 성능 미달로 분리만 허용될 경우 원인을 검토하고 새 출력 디렉터리에 `isolate-design.json`(case 값 wide 또는 closed, 선택 근거)과 A 기준 `reduced.patch`를 남긴다. 별도 C 복사본에 적용해 `bash bench/build_m17.sh C`, `kubio_m17_cycle isolate 89` 순으로 한 번만 실행한다.

## 이번 실행의 보충 검사와 중단 이력

이번 L1에서 먼저 사용한 시간은 14.068초다. [보충 계획](regression-plan.json)은 15초 이내로 설정했다. 재실행 시 남은 시간 안에 들어갈 때만 해당 부분을 추가한다. 다음 명령은 제품을 A로 유지한 경우다.

```bash
cargo fmt --all -- --check
cargo clippy --offline --locked --workspace --all-targets -- -D warnings
cargo check --locked --offline --no-default-features
cargo test --offline --locked --workspace --no-run
cargo build --offline --locked --release
cmp "$KUBIO" "$KUBIO_WORK/A17"
time timeout -k 1s 14s bash -euc 'cargo test --offline --locked --workspace; KUBIO="$KUBIO_WORK/B17" python3 -B tests/files.py; KUBIO="$KUBIO_WORK/A17" python3 -B tests/files.py'
python3 -B tests/docs.py
python3 -B -m unittest discover -s bench -p 'test_m1[234567]*.py'
rustfmt --edition 2024 --check bench/m17_probe.rs
bash -n bench/build_m17.sh
bash -n bench/build_m17tools.sh
```

처음 진단 A에서 D 경로가 시험용 HTTP 예외 목록에서 빠져 예열에 실패했다. [최초 중단본](diag-a-interrupted.json)에는 반환 검사와 H 진단만 완료돼 있다. 첫 복구에서는 변수명 충돌로 서버 기동 전 종료했다. [기동 전 중단본](diag-a-preload.json)도 보존했다. 진단 A는 이전 7초를 차감한 계획으로 동일 실행 파일·소스·배치와 완료 구간을 확인하고 D 진단과 할당 두 구간만 이어서 수집했다. 새 실행은 수정한 도구로 처음부터 정상 진행한다. 이력 복원용 `controller-pre.patch`, `controller-preload.patch`, `probe-pre.patch`는 현재 스크립트에서 각 과거 버전으로 가는 차이다.

완료 후 새 결과만 별도 경로에 보존하고 직접 만든 임시 소스·인증서·빌드 경로를 정리한다. 보관된 원본이나 다른 세션의 작업 경로는 변경하지 않는다.
