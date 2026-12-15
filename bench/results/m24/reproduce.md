# M24 재현과 검산

[결과](../../M24.md) · [계획·도구별 시간](decision.json) · [입력과 빌드 해시](build.json) · [검증 목록](verification.txt)

## 저장된 결과를 검산할 때

Linux x86_64, Bash, Python 3.13을 사용했다. 패키지 준비가 끝나면 검산에 네트워크나 서버가 필요하지 않다. M24의 마지막 문서 커밋에 해당하는 저장소 루트에서 실행한다. 후속 변경이 있으면 먼저 해당 시점의 복사본을 만든다. 최적화 모드의 Python은 사용하지 않는다.

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN M21_ORIGIN
source scripts/env.sh
w=$KUBIO_WORK
r=$PWD/bench/results/m24
export UV_CACHE_DIR="$w/uv" RUFF_CACHE_DIR="$w/ruff" PYTHONDONTWRITEBYTECODE=1
uv venv --python 3.13 "$w/py"
uv pip install --python "$w/py/bin/python" -r tests/m23-requirements.txt ruff==0.17.7
source "$w/py/bin/activate"
sha256sum --quiet -c "$r/SHA256SUMS"
python3 -B bench/m24_verify.py | cmp - "$r/decision.json"
files=(scripts/{build_migrate.py,kubio-migrate,migrate_rules.py} scripts/migrate tests/{m24*,test_migrate*}.py bench/m24*.py)
ruff check "${files[@]}"
ruff format --check "${files[@]}"
bash -n bench/m24_run.sh
python3 -B scripts/migrate_rules.py
python3 -B -m unittest discover -s tests -p 'test_migrate_*.py'
```

`bench/m24_verify.py`는 최종 zipapp을 재빌드하고 기록된 SHA와 대조한다. 각 원본 판정기에서 시간·상태·원점 수신·계약 ID·출력 해시를 확인한다. 최종 Rust 실행 파일의 해시는 저장된 실행 계획과 빌드 원장을 대조한다. 이전 실행 중 80번 원점 차단 도입 전의 거절 시험은 공유한 입력의 결과를 최종판과 대조한다. 실패한 두 장치 실행은 시간과 실패 상태만 합산한다. 실제 바이너리는 Git에 저장하지 않았다.

## 이전판과 최종판을 준비할 때

M23 검산기는 당시 도구에 의존한다. 위 환경을 유지하고 이전판을 별도 복사한다. M24 구현 전에는 깨끗한 작업 트리에서도 같은 검사를 수행했다.

```bash
base=fdafc356d9d4d50de1d50dee23e9946ac16a4e0c
mkdir "$w/m23"
git archive "$base" | tar -x -C "$w/m23"
(
  cd "$w/m23"
  sha256sum --quiet -c bench/results/m23/SHA256SUMS
  python3 -B bench/m23_verify.py | cmp - bench/results/m23/decision.json
  CARGO_TARGET_DIR="$w/old" cargo build --release --locked
)
cargo fmt --all -- --check
for arm in new lean; do
  args=()
  if [[ $arm == lean ]]; then args=(--no-default-features); fi
  (
    export CARGO_TARGET_DIR="$w/$arm"
    cargo build --release --locked "${args[@]}"
    cargo clippy --workspace --locked --all-targets "${args[@]}" -- -D warnings
    cargo test --workspace --offline --locked "${args[@]}" --no-run
  )
done
python3 -B scripts/build_migrate.py --out "$w/kubio-migrate"
cp -r bench/rust-origin "$w/m21-origin"
(
  cd "$w/m21-origin"
  git apply --no-index "$w/m23/tests/m21_origin.patch"
  CARGO_TARGET_DIR="$w/m21-origin-target" cargo +1.100.1 build --release --locked
)
sha256sum "$w"/{new,old,lean}/release/kubio "$w/kubio-migrate" \
    /usr/bin/caddy "$w/m21-origin-target/release/rust-origin"
"$w/kubio-migrate" --version
/usr/bin/caddy version
```

Rust 1.100.1, 기존 잠금 파일과 일반 release를 사용한다. 실행 경로와 빌드 시점의 입력이 다르면 해시가 달라질 수 있다. 원장을 덮어쓰지 않는다. 테스트 장치는 `/usr/bin/caddy`의 2.11.9 해시를 강제한다. [CLI 사용 절차](../../../docs/migrate-cli.md)는 이 비교용 도구를 설치하지 않아도 된다.

## 새 루프백 시험을 명시적으로 실행할 때

로컬 Caddy와 OpenSSL, GNU time·timeout, zstd 및 위 Python 환경이 필요하다. 아래 절차는 임시 인증서와 로컬 시험 프로세스만 사용한다. 전체 상한은 330초다. 각 단계의 새 디렉터리, 사전 계획과 청소를 포함한다. 이전 측정이나 독립 호스트 시험을 자동 실행하지 않는다.

```bash
dest=$(mktemp -d "$w/results.XXXXXXXX")
start=$SECONDS
for phase in smoke deadline lifecycle defaults contracts variants negative regression; do
    if (( SECONDS - start > 280 )); then exit 1; fi
    bash bench/m24_run.sh "$phase" "$dest/$phase"
done
python3 -B tests/m24_deadline.py --audit "$dest/deadline/deadline.json"
python3 -B tests/m24_lifecycle.py --audit "$dest/lifecycle/lifecycle.json"
python3 -B tests/m24_defaults.py --audit "$dest/defaults/defaults.json"
python3 -B tests/m24_contracts.py --audit "$dest/contracts/contracts.json"
python3 -B tests/m24_contracts.py --audit "$dest/variants/variants.json"
python3 -B bench/m24_negative.py --audit "$dest/negative/negative.json"
```

[실행 스크립트](../../m24_run.sh)는 기동과 일반 회귀의 예산을 `budget.json`에 먼저 쓴다. Rust 시험은 `--no-run`으로 준비하고 별도 판정기가 있는 단계는 `--dry-run`을 같은 인자로 먼저 실행한다. 단계별 상한 합계 339초 중 오프라인 거절 검사가 20초다. 재시도 시에는 잔여 예산 안에서 새 디렉터리에 해당 단계만 기록한다. 실행마다 포트·자격·인증서가 달라져 입력 SHA가 바뀐다. 같은 실행 내 생성·검사·기동과 세대별 교체 시점의 일치를 검사한다. 개별 판정은 `--audit`과 `tests/m21_{rehearsal,edges}.py --output 파일 --check`로 확인한다.

## 초기 실행을 읽을 때

- `first/`는 최초 서버와 최초 zipapp이다. 경계에 도착한 헤더까지 수신으로 세고 관리 명령의 응답 한도를 개선한 후 서버 관련 전 단계를 새 바이너리로 다시 수행했다.
- `previous-origin/`은 최종 서버와 최초 M21 시험 원점 조합이다. 임시 소스가 프로젝트 밖에 있어 원점에만 시스템 기본 Rust 1.98.0이 쓰였다. ELF `.comment` 확인 후 해당 원점도 Rust 1.100.1로 재빌드하고 회귀 전체를 재실행했다. 두 실행 모두 통과했다.
- `pre-guard/`의 네 단계는 최종 서버와 이전 CLI다. HTTP 80번 원점의 Host 표기 차이를 차단한 후 CLI 사용 단계 네 개를 모두 재실행했다. 최종 채점 원장은 두 하위 디렉터리 밖에 있다.
- [초기 유휴 구성](first/lifecycle-initial/lifecycle.json)에서 `[[site]]` 바로 아래 `respond`를 둬 재로드가 거절됐다. `[[site.route]]`를 추가하고 역방향 400ms 송신 및 잘못된 설정의 원장 대조도 보강했다. [초기 기본값 시험](first/defaults-initial/defaults.json)은 상태 읽기에 필요한 `gate.child`를 등록하지 않아 종료 코드 1이 됐다. 2.09초와 10.33초를 포함했다. 서버의 실패로 채점하지 않았다.
- 초기 파일을 확인할 때만 M24의 **별도 복사본**에서 `patch --batch -p1 < bench/results/m24/pre-guard/restore.patch`로 먼저 이전 CLI와 거절 시험을 복원한다. 그 뒤 `patch --batch -p1 < bench/results/m24/first/restore.patch`로 최초 서버, `patch --batch -p1 < bench/results/m24/first/fixtures.patch`로 두 실패 장치를 복원할 수 있다. 실제 복원 파일을 당시 파일과 대조했다. 기본 작업 트리에 적용하지 않는다.
