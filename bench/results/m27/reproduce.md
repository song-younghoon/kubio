# M27 재현 절차

Linux x86_64에서 저장소 루트와 Bash를 사용한다. `main`은 시작 시 `origin/main`과 같은 `160b7f834f735cf373f8e6b9dde88c04b8c0edc6`였다. [전체 계획](plan.json), [빌드 정보](build.json), [검증 기록](verification.txt), [단계별 시간과 판정](decision.json)을 참고한다. 원본 Caddyfile과 인증 TOML·키는 보존하지 않는다. 실행할 때마다 일회용 자료를 새로 만든다.

## 오프라인 검산

의존성 준비 후에는 네트워크나 실제 서버 기동이 필요 없다. `m27_verify.py`는 패키지를 다시 만들고 검사 원장과 대조한다. 이전 판정기는 이전 입력 그대로 유지한다.

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN M21_ORIGIN PYTHONOPTIMIZE
source scripts/env.sh
w=$KUBIO_WORK
r=$PWD/bench/results/m27
export UV_CACHE_DIR="$w/uv" RUFF_CACHE_DIR="$w/ruff" PYTHONDONTWRITEBYTECODE=1
uv venv --python 3.13 "$w/py"
uv pip install --python "$w/py/bin/python" -r tests/m23-requirements.txt ruff==0.17.7
source "$w/py/bin/activate"
sha256sum --quiet -c "$r/SHA256SUMS"
python3 -B bench/m27_verify.py | cmp - "$r/decision.json"
files=(scripts/{build_migrate.py,kubio-migrate,migrate_rules.py} scripts/migrate tests/{m27*,test_migrate*}.py bench/m27*.py examples/m27/generate.py)
ruff check "${files[@]}"
ruff format --check "${files[@]}"
bash -n bench/m27_run.sh
python3 -B scripts/migrate_rules.py
python3 -B -m unittest discover -s tests -p 'test_migrate_*.py'
```

검산기는 빌드 해시와 각 계획에서 사용한 실행 파일, 사전 조건, 실제 요청·원점 수신과 개별 계약을 다시 대조한다. `before-alias`는 밑줄 이름을 추가로 차단하기 전의 독립된 회귀 자료다. 첫 후보와 최종 후보를 중복 합산해 통과 건수를 늘리지 않는다. 새 실행의 난수·포트·인증서·해시는 별도 원장에 남긴다.

## 새 빌드와 사용 예제

Rust 1.100.1, Cargo.lock과 저장소 버전 설정을 사용한다. 기본 빌드에 HTTP/3가 있다. PGO나 CPU 대상 변경은 없다. M26은 새 키 거절 대조, M25와 M24는 예전 점검 설정 거절 대조에 사용한다. 구판은 임시 디렉터리 안에서만 복원한다.

```bash
mkdir "$w/m26" "$w/m25" "$w/m24"
git archive 160b7f834f735cf373f8e6b9dde88c04b8c0edc6 | tar -x -C "$w/m26"
git archive 041fd6ba7eeb90146e8e1c421dfabbdcfa103e49 -- src Cargo.toml Cargo.lock rust-toolchain.toml | tar -x -C "$w/m25"
git archive f192ff0d7706dac16e0edde60a46f30a50730bd6 -- src Cargo.toml Cargo.lock rust-toolchain.toml | tar -x -C "$w/m24"
(
  cd "$w/m26"
  sha256sum --quiet -c bench/results/m26/SHA256SUMS
  python3 -B bench/m26_verify.py | cmp - bench/results/m26/decision.json
  CARGO_TARGET_DIR="$w/base" cargo build --release --locked
)
(cd "$w/m25"; CARGO_TARGET_DIR="$w/old" cargo build --release --locked)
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
    cargo test --offline --locked --workspace "${args[@]}" --no-run
  )
done
python3 -B scripts/build_migrate.py --out "$w/kubio-migrate"
cp -r bench/rust-origin "$w/m21-origin"
(
  cd "$w/m21-origin"
  git apply --no-index "$w/m26/tests/m21_origin.patch"
  CARGO_TARGET_DIR="$w/m21-origin-target" cargo +1.100.1 build --release --locked
)
sha256sum "$w"/{base,old,ancient,new,lean}/release/kubio "$w/kubio-migrate" \
  "$w/m21-origin-target/release/rust-origin" /usr/bin/caddy
/usr/bin/caddy version
export KUBIO="$w/new/release/kubio" KUBIO_LEAN="$w/lean/release/kubio"
cli="$w/kubio-migrate"
"$cli" --version
python3 -B tests/docs.py
```

[실제 변환 명령](../../../docs/migrate-cli.md#두-계정으로-변환과-차단-확인하기)은 `cli`와 `KUBIO` 변수를 사용한다. 설치용 복사본은 `dist/m27`에 두었고 Git에서 제외했다. 초기 후보의 소스를 확인하려면 새 임시 복사본에서만 아래를 사용한다. 초기 후보를 운영에 사용하지 않는다.

```bash
mkdir "$w/first-src"
git archive HEAD -- src Cargo.toml Cargo.lock rust-toolchain.toml | tar -x -C "$w/first-src"
(cd "$w/first-src"; git apply --no-index --unidiff-zero "$r/before-alias/restore.patch")
```

## 로컬 계약을 별도로 실행할 때

OpenSSL, libcrypt.so.1, `/usr/bin/caddy` 2.11.9, GNU time과 timeout이 필요하다. M26 원본 확인에는 18080·9101·9102가 필요하다. 기존 포트를 점유한 서비스를 중단하지 않는다. 테스트 중에는 셸 추적을 끈다. 각 단계는 고유 출력 경로와 사전 계획을 요구하며 임시 파일과 합성 자격을 정리한다. 아래는 최종판 재현용이다.

```bash
out=$(mktemp -d "$w/rerun.XXXXXXXX")
for phase in preflight native smoke contracts variants http regression serial negative selection https guards shared; do
  bash bench/m27_run.sh "$phase" "$out"
done
python3 -B tests/m27_https.py --audit "$out/https/auth.json"
python3 -B tests/m27_native.py --audit "$out/native/native.json"
python3 -B tests/m27_shared.py --audit "$out/shared/shared.json"
python3 -B bench/m27_guards.py --audit "$out/guards/guards.json"
```

공통 실행기는 각 단계에서 `--dry-run` 또는 기존 기동 계획을 먼저 확인한다. 같은 결과 루트의 `elapsed` 합을 325초에서 빼며 정리·준비 여유 5초를 둔다. 과거 결과 아래에는 쓰지 않는다. 중단된 단계가 있으면 원본과 사용 시간을 보존한다. 실제 M27에서는 사전 확인 다음에 첫 후보로 native·smoke·contracts·variants·http·regression·negative·selection·serial을 실행한 후 별칭 보호를 보완했다. 그 아홉 단계는 최종 후보로 다시 실행했다. 계획·단계별 집계에 모두 포함했다.

## 의존성 감사 재현

외부 데이터베이스 준비가 필요한 별도 작업이다. 위 `$w/m26`은 구판 독립 복사본이다. RustSec DB의 마지막 커밋 시각은 2026-12-15 19:07:30 UTC다. 전 플랫폼 메타데이터 검사로 확대하지 않는다.

```bash
cargo metadata --locked --offline --format-version 1 --filter-platform x86_64-unknown-linux-gnu > "$w/metadata.json"
cargo tree --locked --offline -p bcrypt -e features
CARGO_TARGET_DIR="$w/audit-target" cargo install cargo-audit --version 0.23.0 --locked \
  --no-default-features --debug --root "$w/audit" --jobs 4
git clone https://github.com/RustSec/advisory-db.git "$w/advisory-db"
git -C "$w/advisory-db" switch --detach e6a4960f44887d97ef7978baf51dbfcb12c89ef2
for file in "$w/m26/Cargo.lock" Cargo.lock; do
  "$w/audit/bin/cargo-audit" audit --db "$w/advisory-db" --no-fetch --file "$file" --json
done
```
