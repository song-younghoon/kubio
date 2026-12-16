# M35 결과를 검산하고 같은 조건을 준비하기

[종합 평가](../../M35.md) · [기능표](../../M35-features.md) · [판정](decision.json) · [빌드](build.json) · [검사 기록](verification.txt) · [시간 배정](plan.json) · [성능 계획](perf.plan.json) · [시료별 CSV](samples.csv) · [장애 실습](../../../examples/m35/README.md)

## 이미 수집한 원본을 오프라인에서 검산하기

Linux x86_64와 Bash를 사용했다. 새 셸에서 M35 기록 시점의 저장소 루트로 이동한다. 이후 소스가 바뀌었으면 해당 기록 커밋을 `git archive`로 별도 디렉터리에 풀어서 검산한다. 이미 같은 Python 환경이 있다면 설치는 생략한다. 설치 이후의 검산에는 Cargo, 기존 배포판이나 네트워크가 필요 없다.

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN M21_ORIGIN M22_LEDGER M35_ORIGIN M35_LOAD
unset PYTHONOPTIMIZE SSLKEYLOGFILE RUSTFLAGS CARGO_ENCODED_RUSTFLAGS
source scripts/env.sh
w=$KUBIO_WORK
export PYTHONDONTWRITEBYTECODE=1 UV_CACHE_DIR="$w/uv" RUFF_CACHE_DIR="$w/ruff"
uv venv --python 3.13 "$w/py"
uv pip install --python "$w/py/bin/python" -r tests/m23-requirements.txt ruff==0.17.7
source "$w/py/bin/activate"
d=bench/results/m35
sha256sum --quiet -c "$d/SHA256SUMS"
python3 -B bench/m35_verify.py | cmp - "$d/decision.json"
python3 -B bench/m35_features.py --check
python3 -B bench/m35_present.py --check
python3 -B bench/m22_hosts.py bench/results/m22/hosts.example.json --dry-run > "$w/m22.preview"
python3 -B bench/test_m22_hosts.py
python3 -B bench/m35_hosts.py "$d/hosts.example.json" --dry-run > "$w/m35.preview"
python3 -B bench/test_m35_hosts.py
python3 -B bench/test_m35_split_report.py
```

- [검산기](../../m35_verify.py)는 공개한 8회 시도와 실패 원본까지 검사한다. [성능 검산](../../m35_score.py)은 시료 순서, 입력과 제품 해시, cgroup CPU 분모, 본문·원점 수신, 히스토그램과 F의 예약별 이진 원장을 대조한다. `perf-NN.bin.gz`는 [기존 예약 형식](../../m22_report.py)의 압축 표본이다. 원시 p99는 판정 파일의 `exact_p99`, M22.5 기준과 비교하는 값은 히스토그램의 `p99`다. 1~34는 1부터 매긴 측정 순번이다.
- [서비스 검산](../../../examples/m35/replay.py)은 서비스 요청과 별도 인증·업무·점검 영수증, 전환·지문·설정 세대·자원 표본을 대조한다. 성능 변조 9종, 서비스별 변조 12종, 같은 커널을 분리 장비로 표시한 입력을 거절한다. [호스트 단위 검사](../../test_m35_hosts.py)는 누락·중복·조건·시계·파일 손상 등을 다룬다.
- `m35_present.py`의 설명과 수치는 이 판정 파일에 고정했다. `--check`는 두 형식을 다시 렌더링해 저장본과 비교하고 HTML에서 표를 읽어 Markdown의 167행과 문단을 대조한다. HTML은 로컬 파일로 열 수 있다. Chrome의 오프라인 모드에서 본문 너비 320·390·1280픽셀과 도표 24점, 추가 요청 0건을 확인했다.

## 주문 서비스만 실습하기

위 환경에서 다음 명령으로 현재 저장소의 기본 기능 일반판을 빌드한다. Rust 1.100.1과 C 컴파일러, CMake, OpenSSL 및 Python 시험 의존성이 필요하다. 실행 파일 경로는 `scripts/env.sh`가 정한다. 별도 서버나 인증서가 필요 없다.

```bash
cargo build --locked --release
python3 -B examples/m35/demo.py --kubio "$KUBIO"
```

매번 루프백 주소와 합성 계정·시험 키를 준비하고 종료 시 정리한다. 기본 명령은 예약 부하를 실행하지 않는다. 아래의 전체 단기 시험을 선택하면 기능 실습도 포함하므로 중복 실행하지 않는다.

## 비교에 쓰인 두 소스와 과거 원본 확인

작업 시작 시 main과 origin/main, 실제 원격 main은 K였다. 미푸시 커밋과 인덱스·작업 트리·미추적 변경은 없었다. M35에서 서버 소스와 잠금 파일을 바꾸지 않았다. A는 M22.5 당시 갱신 전 `301022dea0bb1b722b47b4a8121567cdee8a00d4`이며 이번 측정에는 쓰지 않았다. M34는 변경 전 루트와 아래 별도 복사본에서, X는 별도 복사본에서 검산했다.

```bash
mkdir "$w/K" "$w/X"
git archive 14793b836ff8036c233762d366525988ef97bb4a | tar -xf - -C "$w/K"
git archive c0d61fb1491a01de53dab57d132568f612535583 | tar -xf - -C "$w/X"
(
    cd "$w/K"
    sha256sum --quiet -c bench/results/m34/SHA256SUMS
    python3 -B bench/m34_verify.py | cmp - bench/results/m34/decision.json
)
(
    cd "$w/X"
    sha256sum --quiet -c bench/results/m22_5/SHA256SUMS
    python3 -B bench/m22_5_deps.py bench/results/m22_5/deps
    python3 -B bench/m22_5_verify.py | cmp - bench/results/m22_5/decision.json
)
```

[과거 X 절차](../m22_5/reproduce.md)와 [K 절차](../m34/reproduce.md)를 기준으로 했다. 기존 두 dist 파일은 로컬에 있을 때만 [빌드 정보 기록기](../../m35_build.py)가 보관 SHA와 대조한다. 새 복제본에서는 보관본이 없어도 측정할 수 있다. K 재빌드 해시는 같았고 X는 달랐다. 과거 X의 해시가 다른 이유를 확인하지 못했으며 새 X와 새 K로만 변화율을 계산했다.

## 전체 단기 시험을 위한 빌드

다음은 명시적으로 새 시험을 수행할 때만 쓴다. 위의 복사본에 Rust 1.100.1, rustfmt, Clippy, GNU 도구, Go, OpenSSL, zstd, curl, Bubblewrap과 사용자 네트워크 네임스페이스, systemd 사용자 스코프와 통합 cgroup v2가 필요하다. 물리 코어 6개와 발생기용 SMT 짝을 분리할 수 있는지 확인한다. 다른 부하·빌드·프로파일러를 중지할 수 없는 환경은 채점에 쓰지 않는다. 비어 있는 Cargo 캐시라면 세 패키지에서 미리 `cargo fetch --locked`로 준비한다.

```bash
export CARGO_BUILD_JOBS=10
export KUBIO="$w/K/target/release/kubio" KUBIO_X="$w/X/target/release/kubio"
export KUBIO_LEAN="$w/lean/release/kubio"
for arm in K X lean; do
    variant=$arm
    args=()
    export CARGO_TARGET_DIR="$w/$arm/target"
    if [[ $arm == lean ]]; then
        variant=K
        args=(--no-default-features)
        export CARGO_TARGET_DIR="$w/lean"
    fi
    (cd "$w/$variant" && cargo build --release --locked --offline "${args[@]}")
done
for arm in K lean; do
    args=()
    export CARGO_TARGET_DIR="$w/K/target"
    if [[ $arm == lean ]]; then
        args=(--no-default-features)
        export CARGO_TARGET_DIR="$w/lean"
    fi
    (
        cd "$w/K"
        cargo fmt --all --check
        cargo clippy --locked --offline --workspace --all-targets "${args[@]}" -- -D warnings
        cargo test --locked --offline --workspace "${args[@]}" --bins
        cargo test --locked --offline --workspace "${args[@]}" --test integration --no-run
    )
done
export CARGO_TARGET_DIR="$w/K/target"
bash bench/build_m22tools.sh
cp -r bench/rust-origin "$w/origin"
for patch in m17origin m19origin m20origin; do
    (cd "$w/origin" && git apply --no-index "$OLDPWD/bench/$patch.patch")
done
(cd "$w/origin" && CARGO_TARGET_DIR="$w/origin20-target" cargo build -j3 --locked --offline --release)
PYTHONPATH=bench python3 -B - <<'PY'
from m8 import openssl, work
p = work() / "m8-certs"
p.mkdir(mode=0o700)
openssl(p)
PY
python3 -B scripts/build_migrate.py --out "$w/kubio-migrate"
python3 -B scripts/migrate_rules.py
python3 -B -m unittest discover -s tests -p 'test_migrate*.py'
for bin in "$KUBIO" "$KUBIO_LEAN"; do
    PATH="$w/py/bin" KUBIO="$bin" python3 -B tests/docs.py
    "$bin" --help
    "$bin" cert events --help
done
ruff format --check bench/m35*.py bench/test_m35*.py examples/m35
ruff check --select F bench/m35*.py bench/test_m35*.py examples/m35
```

제품 K와 X 및 HTTP/3 제외판의 빌드·정적 검사·단위 시험 구간은 약 176초였다. Go 도구와 원점 빌드, 설치, 일반 단위·오프라인 검산은 실서버 시계에서 분리했다. Rust 경고·Python 형식과 Pyflakes 검사를 통과했다. 별도 Ruff 전체 규칙에서 성능 실행기의 dict 표기·split 제안과 실습의 import 정렬 지적이 남았다. 두 파일은 당시 시험에 사용한 원본 해시를 보존했다.

## 같은 조건으로 새 원장 만들기

아래 명령은 로컬 서버를 기동하고 합성 부하를 발생시킨다. 별도 원격 접근이 없다. [실행기](../../m35_run.py)가 매 단계 같은 인자로 먼저 `--dry-run`을 실행하고, 통과한 경우에만 본 실행을 시작한다. 내부 325초, 외부 여유 5초다. 기동 19초, L2 180초, 서비스 46초, 역할 실습 30초, 기능 전용 18초, 예비 32초를 배정했다. L2 계획은 전후 직결 4개·같은 K 4개·주 비교 24개에 선택 진단 최대 2개까지 포함해 165.4초다. 시작 전 환경과 [실측 환경](perf.plan.json)을 대조한다.

```bash
out=$(mktemp -d "$w/m35.XXXXXXXX")
python3 -B bench/m35_build.py > "$out/build.json"
for phase in first perf service demo hosts; do
    python3 -B bench/m35_run.py "$phase" "$out"
done
python3 -B bench/m35_first.py "$out/first.json" --audit
python3 -B bench/m35_score.py "$out" --csv > "$out/score.json"
python3 -B examples/m35/demo.py --audit "$out/service.json"
python3 -B examples/m35/demo.py --audit "$out/demo.json"
python3 -B bench/m35_hosts.py "$d/hosts.example.json" --audit-practice "$out/hosts"
```

첫 실패에서 중단한다. 해당 원본과 `*.wall.json`을 보존하고 직접 띄운 하위 프로세스가 모두 종료됐는지 확인한다. 실패한 단계만 예산이 남으면 같은 출력 루트에 `--attempt 2`처럼 다음 번호를 붙여 재시도한다. L2는 재실행하지 않는다. 재시도 결과는 단계명과 번호의 하위 디렉터리에 생기므로 검산 경로도 맞춘다. 원본 비교의 재실행이나 이전 실패 모방은 필요 없다.

- [첫 시도](first.json)는 검사기의 상대 경로 가정, [두 번째](first-2/first.json)는 로컬 TLS 예제의 8080 점유로 중단했다. 절대 경로를 확인하고 별도 네트워크에서 [세 번째](first-3/first.json)를 완료했다. 기동·중단·정리에 세 시도를 모두 포함했다.
- [역할 실습](hosts.wall.json)의 HTTPS 시험기 POST 배출 초과는 [기존 코드로 돌아가는 차이](hosts-to-attempt1.patch)로 남겼다. 같은 검산 한도에서 [재실행](hosts-2.wall.json)을 통과했다. 물리 장비 시험 절차와 실제 역할별 준비 시간은 [분리 시험 안내](../../../docs/m35-hosts.md)를 따른다.
- 로컬 역할 실습에서 보관한 것은 계획·시료·영수증과 해시뿐이다. 시험 인증서와 키·세션·임시 설정·프로세스 로그·실행 파일은 제출하지 않는다. 새 결과를 따로 보관한 후 직접 만든 시험 디렉터리만 정리한다. 장기 시험, 공인 발급, 외부 알림, 배포와 운영 전환은 이 절차에 포함되지 않는다.
