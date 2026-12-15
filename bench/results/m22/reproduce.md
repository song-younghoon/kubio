# M22 원본 검산과 새 로컬 시험

[판정 보고서](../../M22.md) · [도입 판단표](../../../docs/m22-matrix.md) · [분리 호스트 절차](../../../docs/m22-hosts.md) · [검사 기록](../../../docs/verification/m22-linux-x86_64.txt)

## 기존 결과만 확인

Bash에서 저장소 루트로 이동한다. Linux x86_64, Python 3.13, [시험 의존성](../../../tests/requirements.txt)과 zstd를 사용했다. 이미 준비한 환경에서는 아래 설치를 생략한다. `source scripts/env.sh`는 디스크에 이번 작업 전용 폴더를 만든다. 이 문서의 명령은 모두 같은 셸을 전제로 한다.

```bash
set -euo pipefail
unset KUBIO_WORK
source scripts/env.sh
root=$PWD
w=$KUBIO_WORK
r=$root/bench/results/m22
prev=$root/bench/results/m21
export PYTHONDONTWRITEBYTECODE=1 RUFF_CACHE_DIR="$w/ruff"
uv venv --python 3.13 "$w/py"
uv pip install --python "$w/py/bin/python" -r tests/requirements.txt ruff==0.17.7
source "$w/py/bin/activate"
```

다음 검사는 네트워크, 서버 실행이나 새 측정을 필요로 하지 않는다. Python 최적화 모드는 사용하지 않는다. `m22_verify.py`는 M21 지연 두 원본, 실행 파일·도구·설정 해시, 요청 원장과 각 분위수, 표본 상관관계, 장애 및 차등 테스트, 예산과 판정을 다시 계산한다. `SHA256SUMS`의 경로는 저장소 루트 기준이다.

```bash
sha256sum --quiet -c "$r/SHA256SUMS"
sha256sum --quiet -c bench/results/m20/SHA256SUMS
python3 -B bench/m22_verify.py | cmp - "$r/decision.json"
python3 -B bench/m22_matrix.py --check
python3 -B bench/m22_plot.py "$r" | cmp - "$r/latency.svg"
python3 -B bench/m22_hosts.py "$r/hosts.example.json" --dry-run
if test -f dist/m22/kubio-X; then
    (cd dist/m22 && sha256sum --quiet -c SHA256SUMS)
    python3 -B bench/m22_verify.py --release dist/m22/kubio-X | cmp - "$r/decision.json"
fi
```

`dist/m22`은 Git 추적에서 빠진 로컬 보관 경로다. `decision.json`의 A/B/X/C는 이번 측정에 실제 사용한 파일의 해시다. 빌드 경로나 환경이 달라지면 소스가 같아도 바이너리가 달라질 수 있다. `executed/`는 측정 후 형식 정리 또는 출력 디렉터리 분리 전에 사용한 도구를 보존한다. 당시 입력의 해시는 이 사본으로 검산한다. `build/`에는 성공·실패 기록이 함께 있다. 개인키와 운영 비밀값은 필요 없다.

### 이전 작업 검증

`HEAD`와 `start.txt`에 기록한 시점에 이미 추적되지 않는 작업이 있었다. `initial.sha256`은 당시 766개 파일이다. 아래는 임시 복사본에서만 M22 변경 전 상태로 되돌리고 M21 판정과 A 소스까지 확인한다. 두 패치는 각각 제품과 이전부터 있던 문서에 적용한다. 새 M22 파일은 과거 해시 목록에 포함되지 않는다.

```bash
check=$(mktemp -d "$w/restore.XXXXXXXX")
git ls-files -co --exclude-standard -z | tar -cf - --null -T - | tar -xf - -C "$check"
(
    cd "$check"
    git apply --no-index --reverse "$r/product.patch"
    git apply --no-index --reverse "$r/handbook.patch"
    sha256sum --quiet -c "$r/initial.sha256"
    sha256sum --quiet -c bench/results/m21/SHA256SUMS
    python3 -B bench/m21_verify.py | cmp - bench/results/m21/decision.json
    git apply --no-index --reverse "$prev/product.patch"
    sha256sum --quiet -c "$prev/A.sha256"
)
```

## 새로 측정하기 전 준비

이후는 별도 단기 시험을 수행할 때만 사용한다. 이전 시료는 덮어쓰거나 재개하지 않는다. [실행 환경](environment.txt)과 `final.plan.json`의 실제 CPU 배치, SMT, 허용된 cgroup v2 사용자 범위, 버전과 실행 파일을 확인한다. HTTP/2 지원 curl, OpenSSL, taskset, Git, GNU time, Rust stable, Go, M20과 동일한 Caddy 2.11.9가 필요하다. 원본을 내려받는 빌드는 측정과 분리하고 Rust 의존성은 잠금 파일을 따른다. 임시 복사본의 같은 경로에서 A→B→X를 빌드한다. 채점 파일을 각각 복사하고 진단판은 별도 target으로 만든다.

```bash
export CADDY=/usr/bin/caddy
out=$(mktemp -d "$w/out.XXXXXXXX")
mkdir "$w/before" "$w/product"
cp -r src Cargo.toml Cargo.lock "$w/before/"
(
    cd "$w/before"
    git apply --no-index --reverse "$r/product.patch"
    sha256sum --quiet -c "$prev/B.sha256"
)
cp -r "$w/before"/{src,Cargo.toml,Cargo.lock} "$w/product/"
(
    cd "$w/product"
    git apply --no-index --reverse "$prev/product.patch"
    sha256sum --quiet -c "$prev/A.sha256"
    cargo build --release --locked
    cp "$KUBIO" "$w/kubio-A"
    git apply --no-index "$prev/product.patch"
    sha256sum --quiet -c "$prev/B.sha256"
    cargo build --release --locked
    cp "$KUBIO" "$w/kubio-B"
    git apply --no-index "$r/product.patch"
    sha256sum --quiet -c "$r/X.sha256"
    cargo build --release --locked --no-default-features
    cp "$KUBIO" "$w/kubio-lean"
    cargo build --release --locked
    cp "$KUBIO" "$w/kubio-X"
)
bash bench/build_m22tools.sh
bash bench/build_m22detail.sh
cmp "$KUBIO" "$w/kubio-X"
cp -r bench/rust-origin "$w/m20-origin"
(
    cd "$w/m20-origin"
    for delta in m17origin m19origin m20origin; do
        git apply --no-index "$root/bench/$delta.patch"
    done
    CARGO_TARGET_DIR="$w/origin20-target" cargo build --locked --release
)
cp -r bench/rust-origin "$w/m21-origin"
(
    cd "$w/m21-origin"
    git apply --no-index "$root/tests/m21_origin.patch"
    CARGO_TARGET_DIR="$w/m21-origin-target" cargo build --locked --release
)
PYTHONPATH=bench python3 -B - <<'PY'
from m8 import openssl, work
p = work() / "m8-certs"
p.mkdir(mode=0o700)
openssl(p)
PY
export KUBIO="$w/kubio-X" KUBIO_LEAN="$w/kubio-lean"
"$CADDY" version > "$out/version.txt"
"$CADDY" list-modules > "$out/modules.txt"
"$CADDY" list-modules --versions > "$out/caddy.modules"
sha256sum "$CADDY" "$w"/kubio-* "$w"/trace-* "$w/m22load" > "$out/environment.txt"
python3 -B bench/m22_matrix.py --adapt "$CADDY" --data "$out"
cargo fmt --all -- --check
for flags in '' '--no-default-features'; do
    cargo clippy --offline --locked --workspace --all-targets $flags -- -D warnings
    cargo test --offline --locked --workspace --no-run $flags
done
ruff check bench/*m22*.py tests/m22*.py
ruff format --check bench/*m22*.py tests/m22*.py
python3 -B -m unittest discover -s bench -p 'test_*.py'
```

## 루프백 시험 순서

`--dry-run`은 계획을 쓰고 실제 실행은 같은 인자로 계획을 대조한다. `.time`은 외부 경과 초, `.elapsed`는 기능 검사 묶음의 경과와 종료 코드다. 예산은 L1 30초, 지연 분리 110초, 호환성 70초, 최종 120초이며 남은 시간을 단계 사이에서 이전하지 않는다. 정리와 실패를 포함한다. 시간 초과·중단 시 원본을 보존하고 후속 부하는 멈춘다. 재시도하지 않는다. 다른 시험·빌드와 겹치지 않는다. 아래 순서에서 초기 B/C 비교는 신규 TOML 옵션을 뺀 B 설정을 사용한다. 최종 비교에는 B, C, X가 전부 포함된다.

```bash
m22_window() {
    local label=$1 limit=$2 grace=$3
    shift 3
    "$@" --dry-run > "$out/$label.dry"
    /usr/bin/time -f %e -o "$out/$label.time" timeout -k "$grace" "$limit" "$@" > "$out/$label.log" 2>&1
}
m22_window smoke 7 1 python3 -B bench/m22_perf.py smoke "$out/smoke.json"
m22_window streamSmoke 5.7 0.25 python3 -B tests/m22_streams.py --b "$w/kubio-B" --smoke --output "$out/streamSmoke.json"
m22_window sitesSmoke 5.7 0.25 python3 -B tests/m22_sites.py --before "$w/kubio-B" --smoke --output "$out/sitesSmoke.json"
m22_window split 109 1 python3 -B bench/m22_perf.py split "$out/split.json"
for name in config core cargo sites streams mux rehearsal edges drain ops regression; do
    python3 -B bench/m22_checks.py "$name" "$out/$name.json" --dry-run
    python3 -B bench/m22_checks.py "$name" "$out/$name.json"
done
m22_window final 119 1 python3 -B bench/m22_perf.py final "$out/final.json"
if awk '$1 <= 101 { ok=1 } END { exit !ok }' "$out/final.time"; then
    m22_window detail 18 1 python3 -B bench/m22_detail.py "$out/detail.json"
fi
```

발생기 원장은 각 성공의 예약·출발·본문 확인 시각을 저장한다. 실패와 예약 누락은 별도다. `split` 마지막 네 시료는 기록 비용 대조로 두 개에만 원장이 있다. `final` 마지막 네 시료는 지표를 읽는다. `detail`은 별도 진단판의 한 쌍이며 채점에 포함하지 않는다. 실제 시간과 품질은 해당 시험의 새 원본으로만 판정한다. 새 결과의 지연 수치가 이번 기록과 같을 필요는 없다.

```bash
for name in smoke split final; do
    python3 -B bench/m22_report.py "$out/$name.json" > "$out/$name-summary.json"
done
if test -e "$out/detail.json"; then
    python3 -B bench/m22_detail.py "$out/detail.json" --audit > "$out/detail-summary.json"
fi
python3 -B bench/m22_plot.py "$out" > "$out/latency.svg"
python3 -B tests/m22_sites.py --audit "$out/sites.json"
python3 -B tests/m22_sites_test.py "$out/sites.json"
python3 -B tests/m22_streams.py --audit "$out/streams.json"
python3 -B tests/m22_stream_audit.py "$out/streams.json"
python3 -B bench/m22_matrix.py --data "$out" --output "$out"
python3 -B tests/m21_rehearsal.py --output "$out/rehearsal.json" --check
python3 -B tests/m21_rehearsal_test.py "$out/rehearsal.json"
python3 -B tests/m21_timeline.py "$out/rehearsal.json" | cmp - "$out/rehearsal.svg"
for name in mux drain; do
    PYTHONPATH=bench python3 -B "tests/m21_$name.py" --audit "$out/$name.json"
done
for name in ops edges; do
    python3 -B "tests/m21_$name.py" --output "$out/$name.json" --check
done
```

신규 결과와 실행 도구 해시는 별도의 보관 경로에 복사한다. 보고서의 상대 링크를 열 때에는 저장소의 `docs`와 `bench/results/m22`에 해당하는 경로 배치를 사용한다. 실행 종료 후 자신이 만든 프로세스와 임시 소켓이 없는지 확인하고 이번 `$w` 아래의 인증서, 키와 빌드 복사본을 정리한다. 독립 호스트 시험 및 장시간 검증은 이 명령에 들어 있지 않다.
