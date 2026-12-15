# M25 재현 절차

[판정](../../M25.md) · [시작 상태와 빌드 입력](build.json) · [시간·서비스·점검 원장 요약](decision.json) · [검증 목록](verification.txt)

## 오프라인 검산

M25 문서 커밋의 저장소 루트에서 Bash로 실행한다. 후속 변경이 있으면 해당 커밋의 별도 복사본을 쓴다. Linux x86_64, Python 3.13.14와 Git을 사용했다. Python 패키지 설치 뒤 검산에는 네트워크나 서버 기동, Rust 재빌드가 필요 없다. Python 최적화 모드는 끈다.

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN M21_ORIGIN PYTHONOPTIMIZE
source scripts/env.sh
w=$KUBIO_WORK
r=$PWD/bench/results/m25
export UV_CACHE_DIR="$w/uv" RUFF_CACHE_DIR="$w/ruff" PYTHONDONTWRITEBYTECODE=1
uv venv --python 3.13 "$w/py"
uv pip install --python "$w/py/bin/python" -r tests/m23-requirements.txt ruff==0.17.7
source "$w/py/bin/activate"
sha256sum --quiet -c "$r/SHA256SUMS"
python3 -B bench/m25_verify.py | cmp - "$r/decision.json"
files=(scripts/{build_migrate.py,kubio-migrate,migrate_rules.py} scripts/migrate tests/{m25*,test_migrate*}.py bench/m25*.py)
ruff check "${files[@]}"
ruff format --check "${files[@]}"
bash -n bench/m25_run.sh
python3 -B scripts/migrate_rules.py
python3 -B -m unittest discover -s tests -p 'test_migrate_*.py'
```

검산기는 저장된 SHA, 각 실행 전 계획과 원장, 직렬 전환과 요청 ID, 실제 수신, 세대와 자원 반환, 기존 계약 ID와 회귀 결과를 대조한다. 빌드 원장의 서버 해시와 시험 당시 실행 파일 해시를 비교하고 CLI zipapp 두 버전은 임시 경로에서 다시 만들어 대조한다. 초기 시험 장치는 임시 복사본에만 복원한다. 바이너리·개인 키·인증 해시와 요청 자격은 저장하지 않는다.

## 다시 빌드할 때

시작점은 `main`과 `origin/main`이 같은 `f192ff0d7706dac16e0edde60a46f30a50730bd6`이다. 인덱스·작업 트리와 미푸시 범위가 비어 있었다. 시작 전 M24 검산을 통과했다. 이후 구판 검산은 독립 복사본에서 수행한다. 위 환경에서 다음 순서로 빌드한다.

```bash
base=f192ff0d7706dac16e0edde60a46f30a50730bd6
mkdir "$w/m24"
git archive "$base" | tar -x -C "$w/m24"
(
  cd "$w/m24"
  sha256sum --quiet -c bench/results/m24/SHA256SUMS
  python3 -B bench/m24_verify.py | cmp - bench/results/m24/decision.json
  CARGO_TARGET_DIR="$w/old" cargo build --release --locked
)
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
  git apply --no-index "$w/m24/tests/m21_origin.patch"
  CARGO_TARGET_DIR="$w/m21-origin-target" cargo +1.100.1 build --release --locked
)
sha256sum "$w"/{old,new,lean}/release/kubio "$w/kubio-migrate" \
  "$w/m21-origin-target/release/rust-origin" /usr/bin/caddy
"$w/kubio-migrate" --version
/usr/bin/caddy version
```

Rust 1.100.1, 두 잠금 파일, 기본 HTTP/3 포함 일반판 X와 기능 제외 lean을 사용했다. PGO와 추가 CPU 옵션은 없다. 경로가 달라지면 새 바이너리의 해시를 별도 기록한다. M24 장치에 남은 이전 버전 라벨과 무관하게 이번 `old`는 M24, `X`는 M25다. 실행 경로와 해시는 [빌드 정보](build.json)에서 확인한다.

## 실서버를 새로 확인할 때만

위에서 준비한 바이너리와 Caddy 2.11.9, OpenSSL, GNU time·timeout이 필요하다. 이전 실행 디렉터리는 재사용하지 않는다. 개별 단계마다 외부 제한 시간 안에서 준비·계획·실행·정리를 한다. `serial-c`는 최초 개발 시 서버 구현 전에 먼저 실행했다. 아래는 검증된 최종판으로 다시 재생하는 명령이다. 별도 재실행 시에도 330초 상한과 이미 사용한 시간을 합산한다.

```bash
echo 'a563843e11cbce39c557bd429ebb787d56f49d51d9bbb3292cd9b36b37a60cdf  /usr/bin/caddy' | sha256sum -c -
out=$(mktemp -d "$w/rerun.XXXXXXXX")
export out
timeout --kill-after=2 326 bash -euo pipefail -c '
  for phase in serial-c smoke generations serial-x http lifecycle overlap contracts variants regression defaults negative; do
    bash bench/m25_run.sh "$phase" "$out/$phase"
  done
'
python3 -B tests/m25_serial.py --audit "$out/serial-c/serial.json"
python3 -B tests/m25_serial.py --audit "$out/serial-x/serial.json"
python3 -B tests/m25_overlap.py --audit "$out/overlap/overlap.json"
python3 -B tests/m25_generations.py --audit "$out/generations/generations.json"
python3 -B tests/m25_http.py --audit "$out/http/http.json"
python3 -B tests/m25_contracts.py --audit "$out/contracts/contracts.json"
python3 -B tests/m25_contracts.py --audit "$out/variants/variants.json"
python3 -B bench/m25_negative.py --audit "$out/negative/negative.json"
```

`bench/m25_run.sh`는 단계마다 `--dry-run`으로 조건과 상한을 기록한다. `smoke`와 `regression`은 기존 실행기의 예산 파일과 개별 판정기를 사용한다. `contracts`와 `variants`에는 수동 TOML을 복사하지 않는다. 실제 실행마다 포트·인증서·합성 자격이 달라진다. 같은 실행 안에서 입력, 반복 생성, 검증과 기동·재로드 직전 해시를 비교한다. 절대 복귀 시각이나 재제외 횟수를 상수로 고정하지 않는다.

## 보존한 중간 실행

| 실행 | 시간(초) | 구분 |
|---|---:|---|
| `serial-c` | 7.49 | 제품 구현 전 참조판 판별 |
| `generations-plan` | 0.16 | 튜플과 JSON 배열의 비교 오류로 서버 시작 전 중단. 배열로 통일 |
| `overlap-initial` | 35.36 | 사후 판정 실패. 지연 점검의 늦은 쓰기 뒤 일반 요청을 바로 풀어 Caddy 세 건이 799.974·795.726·796.936ms로 800ms에 미달 |
| `initial-cli/` | 37.39 | 초기 zipapp의 다섯 단계. 임계값 2가 예시임을 명확히 하고 헤더 수신 시험을 3종에서 8종으로 확장한 뒤 다시 실행 |
| `pre-group/` | 107.75 | [Prometheus 출력 형식](https://prometheus.io/docs/instrumenting/exposition_formats/#grouping-and-sorting)에 맞춰 TYPE과 표본을 지표별로 모으기 전 서버. CLI는 최종판 |
| 나머지 11단계 | 107.71 | 새 일반판·기능 제외판으로 관련 전 단계 재검증 |

최종 중첩 시험은 첫 지연 점검 수신부터 최소 850ms까지 일반 요청을 잡아 두고 기존 800ms 요구를 유지했다. 중단한 두 실행은 시간에만 포함했다. 경과 시간 합계 295.86초에 실행기 밖 여유 2초를 더해 297.86초로 관리했다. 각 `elapsed`의 마지막 행이 초 단위 실측값이다. 빌드·정적 분석 및 별도 단위와 오프라인 검산은 별도다. `smoke`에 들어간 Cargo 테스트와 서버를 시작하지 않은 `negative`도 보수적으로 합산했다.

중간본 대조는 검산기가 `pre-group/restore.patch`부터 임시 경로에서 적용한다. `initial-cli/restore.patch`가 최초 CLI와 HTTP 시험을, 나머지 두 중단 디렉터리의 `restore.patch`가 해당 시점의 시험 장치를 복원한다. 제품 트리에는 적용하지 않는다.
