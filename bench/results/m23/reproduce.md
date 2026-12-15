# M23 검산과 재현

[결론](../../M23.md) · [명령 사용법](../../../docs/migrate-cli.md) · [검증 환경](verification.txt) · [계약별 결과](decision.json) · [해시](SHA256SUMS)

## 저장된 결과 확인

Linux x86_64 GNU와 Python 3.13, Bash, zstd를 사용했다. 설치는 패키지를 미리 준비한 경우 생략한다. 모든 명령은 저장소 루트에서 실행한다. `python -O`를 사용하지 않는다.

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN
source scripts/env.sh
w=$KUBIO_WORK
r=$PWD/bench/results/m23
export PYTHONDONTWRITEBYTECODE=1 UV_CACHE_DIR="$w/uv" RUFF_CACHE_DIR="$w/ruff"
uv venv --python 3.13 "$w/py"
uv pip install --python "$w/py/bin/python" -r tests/m23-requirements.txt ruff==0.17.7
source "$w/py/bin/activate"
sha256sum --quiet -c "$r/SHA256SUMS"
python3 -B scripts/migrate_rules.py
python3 -B -m unittest discover -s tests -p 'test_migrate_*.py'
python3 -B bench/m23_verify.py | cmp - "$r/decision.json"
```

이 절차에는 실제 서버나 보관 바이너리가 필요 없다. `m23_verify.py`는 단일 파일 CLI를 다시 만들어 계획에 기록한 SHA-256과 대조하고 예제 진단을 재생한다. 이어 판정기에서 기동·재로드 해시, 응답과 원점, 사례 집합, 규칙 차단, 시간 상한을 검산한다. 개별 원장은 다음과 같이 검사한다.

```bash
python3 -B tests/m23_contracts.py --audit "$r/contracts.json"
python3 -B tests/m23_contracts.py --audit "$r/variants.json"
python3 -B bench/m23_negative.py --audit "$r/negative.json"
```

M22.5에서는 수동 TOML과 Caddy를 대조한 기록을 재사용했다. [당시 사이트](../m22_5/checks/sites.json)와 [스트림](../m22_5/checks/streams.json), 두 바이너리 해시는 [검증 기록](verification.txt)에 있다. 이전 검사기는 당시 테스트와 문서도 검증한다. 현재 파일을 되돌리지 않고 해당 커밋의 복사본에서 확인한다.

```bash
base=c0d61fb1491a01de53dab57d132568f612535583
git merge-base --is-ancestor "$base" HEAD
mkdir "$w/m225"
git archive "$base" | tar -xf - -C "$w/m225"
(
    cd "$w/m225"
    sha256sum --quiet -c bench/results/m22_5/SHA256SUMS
    python3 -B bench/m22_5_verify.py | cmp - bench/results/m22_5/decision.json
)
```

## 별도 요청 시 단기 시험 재실행

지원 기준은 프로젝트 고정 Rust 1.100.1, OpenSSL, GNU time, zstd 및 위 시험 의존성이다. `/usr/bin/caddy`는 2.11.9다. `dist/m22_5/kubio-X`와 Caddy는 [원본 해시](contracts.plan.json)와 일치해야 한다. 로컬 보관 파일은 Git에 포함하지 않는다. 없으면 [M22.5 빌드 절차](../m22_5/reproduce.md#빌드-재현)로 별도 복원한다. 해시가 다르면 이 대조판으로 채점하지 않는다. 일반 사용자의 설정 분석·변환에는 이 보관 파일이 필요 없다.

```bash
cargo fmt --all -- --check
for arm in default lean; do
    args=()
    if [[ $arm == lean ]]; then args=(--no-default-features); fi
    export CARGO_TARGET_DIR="$w/target-$arm"
    cargo clippy --locked --workspace --all-targets "${args[@]}" -- -D warnings
    cargo test --locked --workspace "${args[@]}" --no-run
    cargo build --locked --release "${args[@]}"
    sha256sum "$CARGO_TARGET_DIR/release/kubio"
done
files=(scripts/{build_migrate.py,kubio-migrate,migrate_rules.py} scripts/migrate tests/{m23*,test_migrate*}.py bench/m23*.py)
ruff check "${files[@]}"
ruff format --check "${files[@]}"
python3 -B scripts/build_migrate.py --out "$w/kubio-migrate"
python3 -B scripts/build_migrate.py --out "$w/second"
cmp "$w/kubio-migrate" "$w/second"
sha256sum "$w/kubio-migrate"
export CADDY=/usr/bin/caddy
/usr/bin/time -f %e -o "$w/final.time" bench/m23_run.sh "$w/new" "$PWD/dist/m22_5/kubio-X"
python3 -B tests/m23_contracts.py --audit "$w/new/contracts.json"
python3 -B tests/m23_contracts.py --audit "$w/new/variants.json"
python3 -B bench/m23_negative.py --audit "$w/new/negative.json"
```

[실행기](../../m23_run.sh)는 `.toml.in`을 복사하지 않고 격리 디렉터리에 TOML이 없는지 확인한다. Caddyfile 두 개, 공개 정적 파일, 판정기와 기존 건수·해시만 사용한다. 각 단계에서 같은 인수로 `--dry-run`을 먼저 실행한다. 계약과 진단은 50초 예상, 변형은 90초 예상, 차단은 25초 예상, 기동·기능은 26초 예상이다. 각 명령은 새 경로에만 쓴다. 재시도·준비·정리를 더해 30/150/150초와 합계 330초를 지킨다. 부하 측정, PGO, L4와 외부 배포는 포함하지 않는다.

실제 서버는 직접 실행한 루프백 프로세스다. 클라이언트는 일회용 인증서를 검증하고, 원점과 인증값은 로컬에서 합성한다. 포트·자격·경로가 매번 바뀌므로 새 실행의 TOML 해시는 **그 실행 안에서** 최초 생성, 반복 생성, 적용 직전을 비교한다. `contracts.json`의 `original`은 원본 P16 차단, `streams`는 두 세대, `sites-minus-health-timeout`은 한 줄을 제거한 별도 진단이다. `variants.json`도 원본 점수에서 제외한다. `negative.json`에는 종료 코드, 진단 위치, 정상 반복 해시만 남긴다.

## 초기 실행 추적

첫 실행 이후 동일 길이 경로의 정렬과 인증 경계, 리스너 충돌 처리를 보완했다. [초기 원본](preflight/)은 시간 예산과 재현용이다. 다음 복원은 별도 복사본에서만 한다. 초기 바이너리로 새 설정을 배포하지 않는다.

```bash
mkdir "$w/previous"
cp -a --parents scripts/kubio-migrate scripts/{migrate,build_migrate.py} \
    bench/{m23_negative.py,results/m22_5/checks-summary.json} "$w/previous/"
(
    cd "$w/previous"
    patch --batch -p1 < "$r/preflight/restore.patch"
    python3 -B scripts/build_migrate.py --out "$w/previous/cli"
    sha256sum "$w/previous/cli"
    python3 -B bench/m23_negative.py --audit "$r/preflight/negative.json"
)
python3 -B tests/m23_contracts.py --audit "$r/preflight/contracts.json"
python3 -B tests/m23_contracts.py --audit "$r/preflight/variants.json"
```

초기 패키지 SHA-256은 `331211e28ef7d0784efe0008bd9fe103cf6c298f81fec5b875b71fbd71bff01c`다. 최종 패키지는 `89f52f60d83ebbb3e9f1d43d379e6a225320a38bc95d1a46f415ac3387f1cea6`이다.
