# M26 검산 및 재현

저장소 루트에서 Bash로 실행한다. 과거 결과는 읽기 전용이다. [빌드 환경](build.json), [사전 기대값](model.json), [판정](decision.json), [별도 검사](verification.txt), [해석](../../M26.md)을 함께 본다. 시작 시 `main`과 `origin/main`은 `041fd6ba7eeb90146e8e1c421dfabbdcfa103e49`였고 인덱스·작업 트리·미푸시 범위는 비어 있었다.

## 저장된 원장 검산

의존성을 준비한 뒤에는 네트워크와 서버 기동이 필요 없다. Linux x86_64와 Python 3.13.14에서 검증했다. Python 최적화는 끈다.

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN M21_ORIGIN PYTHONOPTIMIZE
source scripts/env.sh
w=$KUBIO_WORK
r=$PWD/bench/results/m26
export UV_CACHE_DIR="$w/uv" RUFF_CACHE_DIR="$w/ruff" PYTHONDONTWRITEBYTECODE=1
uv venv --python 3.13 "$w/py"
uv pip install --python "$w/py/bin/python" -r tests/m23-requirements.txt ruff==0.17.7
source "$w/py/bin/activate"
sha256sum --quiet -c "$r/SHA256SUMS"
python3 -B bench/m26_model.py | cmp - "$r/model.json"
python3 -B bench/m26_verify.py | cmp - "$r/decision.json"
files=(scripts/{build_migrate.py,kubio-migrate,migrate_rules.py} scripts/migrate tests/{m26*,test_migrate*}.py bench/m26*.py)
ruff check "${files[@]}"
ruff format --check "${files[@]}"
bash -n bench/m26_run.sh
python3 -B scripts/migrate_rules.py
python3 -B -m unittest discover -s tests -p 'test_migrate_*.py'
```

검산기는 M25 직렬 원장으로 기대값을 재생하고 실제 전환·도달·세대·중첩 순서를 다시 계산한다. M26 zipapp을 임시 디렉터리에 다시 만들어 해시와 기본 검사·명시적 선택·비교 JSON도 대조한다. Rust 산출물은 당시 기록 간에 해시를 대조한다. 원본 계정, 키, 인증 해시와 바이너리는 보관물에 넣지 않는다.

## 새로 빌드할 때

M25 검산은 변경 전에 통과했다. 이후 구판의 패키징 입력이 필요할 때는 아래 별도 복사본을 쓴다. M24는 기존 M25 거절 시험의 구판 검사기다. M26 집계 키 거절과 시한 생략 대조에는 M25를 쓴다. 참조판은 `/usr/bin/caddy` 2.11.9다.

```bash
mkdir "$w/m25" "$w/m24"
git archive 041fd6ba7eeb90146e8e1c421dfabbdcfa103e49 | tar -x -C "$w/m25"
git archive f192ff0d7706dac16e0edde60a46f30a50730bd6 -- src Cargo.toml Cargo.lock rust-toolchain.toml | tar -x -C "$w/m24"
(
  cd "$w/m25"
  sha256sum --quiet -c bench/results/m25/SHA256SUMS
  python3 -B bench/m25_verify.py | cmp - bench/results/m25/decision.json
  CARGO_TARGET_DIR="$w/old" cargo build --release --locked
)
(cd "$w/m24"; CARGO_TARGET_DIR="$w/ancient" cargo build --release --locked)
rustc -Vv
cargo fmt --all -- --check
for arm in new lean; do
  args=()
  if [[ $arm == lean ]]; then args=(--no-default-features); fi
  (
    export CARGO_TARGET_DIR="$w/$arm"
    cargo build --release --locked "${args[@]}"
    cargo clippy --locked --workspace --all-targets "${args[@]}" -- -D warnings
    cargo test --locked --offline --workspace "${args[@]}" --no-run
    cargo test --locked --offline --workspace "${args[@]}" --bin kubio proxy::probe::tests
  )
done
python3 -B scripts/build_migrate.py --out "$w/kubio-migrate"
cp -r bench/rust-origin "$w/m21-origin"
(
  cd "$w/m21-origin"
  git apply --no-index "$w/m25/tests/m21_origin.patch"
  CARGO_TARGET_DIR="$w/m21-origin-target" cargo +1.100.1 build --release --locked
)
sha256sum "$w"/{ancient,old,new,lean}/release/kubio "$w/kubio-migrate" \
  "$w/m21-origin-target/release/rust-origin" /usr/bin/caddy
"$w/kubio-migrate" --version
/usr/bin/caddy version
```

일반 release, Rust 1.100.1과 저장소 잠금 파일을 쓴다. 추가 CPU 플래그와 PGO는 쓰지 않았다. 경로 등에 따라 달라진 해시는 별도 기록한다. `new` 하나를 K와 X에 공용으로 쓴다. 구판 시험기에서 X는 정책 선택과 무관하게 M26 후보를 가리킨다. 이번에 `dist/m26`에 복사한 일반판과 CLI는 `new`와 zipapp의 해시가 각각 같았다. 새 작업 트리에서는 위에서 준비한 `$w/new/release/kubio`와 `$w/kubio-migrate`를 바로 쓸 수 있다.

## 실제 시험을 별도로 재현할 때만

직접 띄운 루프백 서비스와 일회용 자격만 사용한다. 원본 예제는 18080·9101·9102 포트가 비어 있어야 한다. 충돌하면 다른 서비스를 중지하지 않는다. 원래 배정은 직렬 60초, 중첩 90초, 세대·장애 70초, 계약·회귀 80초, 여유 30초다. 각 실행기는 새 디렉터리에서 계획을 먼저 생성하고 단계별 제한과 정리를 적용한다. 아래는 독립 재실행의 전체 상한도 묶어 둔 예다. 실패하면 해당 출력을 보존하고 사용 시간에 더한다.

```bash
export out=$(mktemp -d "$w/rerun.XXXXXXXX")
export w
timeout --kill-after=2 326 bash -euo pipefail <<'RUN'
for phase in generations overlap serial smoke contracts variants http regression negative defaults lifecycle; do
  bash bench/m26_run.sh "$phase" "$out/$phase"
done
mkdir "$out/selection"
cmd=(python3 -B bench/m26_selection.py --cli "$w/kubio-migrate" --old "$w/old/release/kubio" --kubio "$w/new/release/kubio" --output "$out/selection/selection.json")
"${cmd[@]}" --dry-run
/usr/bin/time -f %e -o "$out/selection/elapsed" "${cmd[@]}"
RUN
for phase in serial overlap generations contracts; do
  PYTHONPATH="$PWD/bench" python3 -B "tests/m26_$phase.py" --audit "$out/$phase/$phase.json"
done
```

실측 때는 각 단계 시작 전에 325초에서 이미 쓴 경과 시간을 뺀 정수 초로 외부 제한을 줄였다. 원본 예제의 선택 검사는 `dist/m26` 복사본으로 실행했다. 단계별 원장을 보존하고 새 시험의 동적 포트·인증서·해시·타임스탬프와 과거 데이터를 섞지 않는다. 실시간 관측이 달라져도 M25 수치를 합격 기준으로 사용하지 않는다.
