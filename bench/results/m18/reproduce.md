# M18 측정 재현

[저장본 검산](../../M18.md#저장본-검산)은 부하를 만들지 않는다. 아래 절차는 새 시험용이다. Linux x86_64, glibc, systemd 사용자 scope와 cgroup v2, 사용 가능한 물리 코어 6개, stable Rust, Go, uv, OpenSSL, C 컴파일러, zstd가 필요하다. Caddy는 환경 기록 및 예제 변환에만 사용한다. 처음 빌드할 때 의존성 설치가 필요하다.

## 기준선과 구성

M18 반영 직후의 작업 트리를 사용한다. 실제 저장소의 미커밋 변경이 포함된 별도 복제본에서만 A를 만든다. 기존 결과와 겹치지 않게 새 디렉터리를 지정한다.

```bash
set -euo pipefail
unset KUBIO_WORK
source scripts/env.sh
w="$KUBIO_WORK"
export CARGO_HOME="$w/cargo" UV_CACHE_DIR="$w/uv-cache"
export PYTHONDONTWRITEBYTECODE=1 CADDY=/usr/bin/caddy
out=$(mktemp -d "$w/results.XXXXXXXX")
replica=$(mktemp -d "$w/replica.XXXXXXXX")
cp -a . "$replica/"
cd "$replica"
saved="$PWD/bench/results/m18"
(cd "$saved" && sha256sum --quiet -c SHA256SUMS)
sha256sum --quiet -c "$saved/SOURCES.sha256"
uv venv --python 3.13 "$w/venv"
uv pip install --python "$w/venv/bin/python" -r tests/requirements.txt
export PATH="$w/venv/bin:$PATH"
python3 -B bench/m18_verify.py | cmp - "$saved/applied.json"
test "$PWD" = "$replica"
git apply --no-index -R "$saved/candidate.patch"
python3 -B bench/m17_verify.py | cmp - bench/results/m17/retained.json
for arm in A C T B; do
    mkdir "$w/$arm"
    cp -r Cargo.toml Cargo.lock src "$w/$arm/"
done
(cd "$w/B" && git apply --no-index "$saved/../m17/candidate.patch")
(cd "$w/T" && git apply --no-index "$saved/../m17/transport.patch")
python3 -B bench/m18_build.py prepare "$out"
PYTHONPATH=bench python3 -B - <<'PY'
from m8 import openssl, work
certs = work()/'m8-certs'
certs.mkdir(mode=0o700)
openssl(certs)
PY
for arm in A B; do
    find "$w/$arm/src" -name '*.rs' -exec touch {} +
    time bash bench/build_m17.sh "$arm"
    cp "$w/${arm}17" "$w/${arm}18"
done
time bash bench/build_m17tools.sh
time python3 -B bench/m18_build.py diag
```

`build_m17.sh`은 release 링크 결과와 map 생성용 재링크를 비교한다. 같은 Cargo target을 쓰므로 각 소스의 변경 시각을 빌드 직전에 갱신한다. 최초 실행에서 이 절차가 없던 B의 잘못된 재사용은 비교로 검출해 제외했다. 진단용 hyper-util 0.1.22는 디스크 임시 Cargo 경로 밖의 독립 복사본에서만 변경한다. C와 T는 일반 빌드도 만들고 진단에는 네 계측 빌드를 사용한다.

## 단계별 실행

단계 상한은 중단과 정리까지 진단 85초, L1 30초, 주 135초, 후속 80초다. 다른 빌드나 부하와 병행하지 않는다. 중단 시 기존 원본을 보존하고 이미 사용한 시간을 차감한다. 같은 부하를 통째로 반복하지 않는다.

```bash
kubio_m18_cycle() {
    local phase="$1" bound="$2"
    local -a cmd=(python3 -B bench/m18.py --phase "$phase" --output "$out/$phase.json")
    "${cmd[@]}" --dry-run
    { time timeout --kill-after=1s "${bound}s" "${cmd[@]}"; } 2>&1 | tee "$out/$phase.log"
    python3 -B bench/m18_report.py "$out/$phase.json" > "$out/$phase-summary.json"
}
kubio_m18_cycle diag 84
cp "$saved/candidate.patch" "$out/"
PYTHONPATH=bench python3 -B - "$out" <<'PY'
from pathlib import Path
import json,sys
from experiment import digest
from m8 import HERE
d = Path(sys.argv[1])
plan = dict(replication='M18 X',rules=digest(HERE/'m18_plan.py'),
            inputs={k:digest(d/k) for k in ('diag.json','diag-summary.json','candidate.patch')})
(d/'design.json').write_text(json.dumps(plan,indent=2))
PY
cp -r "$w/A" "$w/X"
(cd "$w/X" && git apply --no-index "$out/candidate.patch")
(cd "$w/X" && cargo fmt --all -- --check && cargo clippy --workspace --locked --offline --all-targets -- -D warnings && cargo test --offline --locked --bin kubio && cargo check --locked --offline --no-default-features)
time python3 -B bench/m18_build.py X
kubio_m18_cycle smoke 29
kubio_m18_cycle primary 134
if python3 -B -c 'import json,sys; sys.exit(json.load(open(sys.argv[1]))["next"]!=["follow"])' "$out/primary-summary.json"; then
    kubio_m18_cycle follow 79
    python3 -B bench/m18_samples.py "$out"/{diag,primary,follow}.json > "$out/samples.csv"
fi
```

측정기에서 A·X를 비교하는 기존 검사 일부는 두 번째 대상을 B라고 부른다. `smoke.json`의 `fixture_arms`와 실행 파일 해시를 확인한다. `diag.json`의 B는 M17 원본 패치다. 새 주 실험이 미달하면 follow를 실행하지 않는다. 원인 확인이 필요한 경우에만 실패 조건을 `isolate-design.json`의 case 필드에 closed 또는 wide로 명시하고 제거 근거와 A 기준 `reduced.patch`를 남긴다. 별도 Y에 적용한 뒤 `python3 -B bench/m18_build.py Y`와 `kubio_m18_cycle isolate 79`를 사용한다. Y는 채택 대상에서 제외한다.

## 보충 검사와 반영 확인

아래는 이번 통과 경로에서 사용한 명령이다. 실제 smoke 경과를 확인해 L1 잔여 시간 안에서만 진행한다. [힙 관측 계획](heap-plan.json)은 종료까지 6초, [제품 검사 계획](post-plan.json)은 종료까지 11초다. 기록한 선행 시간은 이번 실행에 해당한다. 재현 시에도 누적 30초를 지킨다. `malloc_trim`은 보충 검사용 자식 프로세스에서만 호출한다.

```bash
cc -std=c11 -D_GNU_SOURCE -pthread -shared -fPIC -O2 -Wall -Wextra -Werror bench/m18_heap.c -o "$w/heap.so"
python3 -B bench/m18_heap.py "$out/heap.json" --dry-run
time timeout -k 1s 5s python3 -B bench/m18_heap.py "$out/heap.json"
python3 -B -c 'import json,sys; assert json.load(open(sys.argv[1]))["eligible_for_review"]' "$out/follow-summary.json"
```

수치뿐 아니라 측정기 포화, 자원 잔류, 예기치 않은 오류까지 검토하고 통과했을 때만 복제본에 반영한다.

```bash
test "$PWD" = "$replica"
git apply --no-index "$out/candidate.patch"
diff -qr src "$w/X/src"
cargo fmt --all -- --check
cargo clippy --offline --workspace --locked --all-targets -- -D warnings
cargo check --locked --offline --no-default-features
cargo test --offline --locked --workspace --no-run
cargo clean --release -p kubio --offline
cargo build --offline --locked --release
cmp "$KUBIO" "$w/X18"
cat "$saved/post-plan.json"
time timeout -k 1s 10s bash -euc 'cargo test --workspace --locked --offline; KUBIO="$KUBIO_WORK/A18" python3 -B tests/files.py; python3 -B tests/files.py'
python3 -B tests/docs.py
python3 -B -m unittest discover -s bench -p 'test_*.py'
```

새 결과와 판정은 실행한 경로에 맞춰 별도로 보존한다. 작업이 끝나면 자신이 만든 임시 경로의 인증서, 빌드, 소스와 실행 자원만 정리한다.
