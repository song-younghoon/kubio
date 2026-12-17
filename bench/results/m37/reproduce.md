# M37 기록 확인과 후보 재현

[판정](../../M37.md) · [도구 및 소스](build.json) · [일반판과 입력](perf.plan.json) · [후보 N](candidate.patch) · [실패 보존](attempts.md) · [검증 기록](validation.md)

## 환경과 오프라인 검산

Linux x86_64와 Bash, Git, GNU 도구, Python 3.13을 사용한다. 저장소 루트에서 시작한다. 이후 커밋이 있으면 `rev`에 M37 기록 커밋을 지정한다. 시험 패키지 준비에는 미리 채운 로컬 캐시 또는 별도의 설치 환경이 필요하다. 아래 검산은 서버 기동과 네트워크 호출 없이 실행할 수 있다. 이미 시험 환경이 있으면 가상환경 생성·설치·활성화 세 줄을 생략한다.

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN M21_ORIGIN M22_LEDGER M35_ORIGIN M35_LOAD M36_CHECK_TREE
unset PYTHONOPTIMIZE PYTHONPATH SSLKEYLOGFILE RUSTFLAGS CARGO_ENCODED_RUSTFLAGS
unset CARGO_BUILD_TARGET CARGO_BUILD_RUSTFLAGS CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS
unset RUSTC_WRAPPER RUSTC_WORKSPACE_WRAPPER
source scripts/env.sh
w=$KUBIO_WORK
export PYTHONDONTWRITEBYTECODE=1 UV_CACHE_DIR="$w/uv" RUFF_CACHE_DIR="$w/ruff" CARGO_BUILD_JOBS=10
rev=$(git rev-parse HEAD)
mkdir "$w/audit"
git archive "$rev" | tar -xf - -C "$w/audit"
uv venv --python 3.13 "$w/py"
uv pip install --python "$w/py/bin/python" -r "$w/audit/tests/m23-requirements.txt" ruff==0.17.7
source "$w/py/bin/activate"
(
    cd "$w/audit"
    d=bench/results/m37
    sha256sum --quiet -c "$d/SHA256SUMS"
    python3 -B bench/m37_verify.py | cmp - "$d/decision.json"
)
```

검산기는 K의 빌드 입력과 대조한 뒤 임시 디렉터리에서만 N 패치를 적용한다. 실측한 N의 Rust 파일 전체와 잠금 파일, 입력·실행 순서·결과, 각 요청의 D·R·E 및 수신 수, 거절·세대·설정·자원·상한을 확인한다. 검산용 사본 변조와 실제 실패 시도는 따로 센다. 기존 edge 첫 실패와 두 번째 성공의 파일 위치는 이 실행 기록에 고정돼 있다.

M36은 해당 커밋 전용 복사본으로 검산한다.

```bash
mkdir "$w/m36"
git archive f0a8b3a59d5a13a096a9b9c2ba0ebe22ee5dd9df | tar -xf - -C "$w/m36"
(
    cd "$w/m36"
    sha256sum --quiet -c bench/results/m36/SHA256SUMS
    python3 -B bench/m36_verify.py | cmp - bench/results/m36/decision.json
    python3 -B bench/m36_present.py --check
)
```

## 짧은 기능 실습

설치된 Rust 1.100.1과 잠금 파일의 Cargo 캐시, C/C++ 도구, CMake, OpenSSL 및 원본 커밋을 가진 저장소가 필요하다. 위 셸에서 Git 저장소 루트로 돌아온 뒤 실행한다. 실습 명령은 자체 임시 복사본에서만 후보를 빌드하고 준비된 Python 환경을 사용한다. `--dry-run`을 붙이면 빌드·계획 확인까지만 수행한다.

```bash
bash examples/m37/run.sh
```

## 별도로 승인한 로컬 재측정

실습만 필요하면 여기서 끝낸다. 새 검증에는 Rust 1.98.0도 계측 원점에만 필요하다. Go, rustfmt·Clippy, curl, zstd, Bubblewrap과 사용자 네임스페이스, taskset, cgroup v2, /proc의 smaps·schedstat와 CPU 통계를 준비한다. 역할별 물리 코어 두 개씩과 발생기 SMT 짝이 필요하다. 측정 창에는 컴파일, 프로파일링 및 다른 시험을 겹치지 않는다. Git 이력이 있는 M37 저장소 루트, 비어 있는 시험 출력과 위 환경을 사용한다.

```bash
bash bench/m37_build.sh
export KUBIO="$w/N/target/release/kubio" KUBIO_LEAN="$w/lean/target/release/kubio"
out="$w/results"
mkdir "$out"
python3 -B scripts/build_migrate.py --out "$w/kubio-migrate"
python3 -B scripts/migrate_rules.py
python3 -B -m unittest discover -s tests -p 'test_migrate*.py'
python3 -B bench/test_m37_perf.py
bash bench/m37_table.sh > "$out/table.json"
for phase in smoke shop edge orders perf grpc; do
    python3 -B bench/m37_run.py "$phase" "$out"
done
python3 -B bench/m37_perf_verify.py "$out" --csv --markdown
PYTHONPATH=bench python3 -B - "$out" <<'PY'
from pathlib import Path
import sys, m37_edge, m37_grpc
from examples.m35 import replay as old
from examples.m37 import replay as new
base=Path(sys.argv[1])
print(old.audit(base/'orders.json')['contracts'])
print(new.markdown(new.verify(base)))
print(m37_edge.verify(base))
print(m37_grpc.verify(base))
PY
```

- [단계 실행기](../../m37_run.py)는 단계별 준비·dry-run·실행·정리 시간을 합산한다. 동일 출력에서 성공 단계를 반복할 수 없다. L2는 한 번만 시도한다. 중단하면 남은 시간을 확인하고 미완료 원본을 보존한다. 원인이 해결된 기능 시험만 같은 디렉터리에서 다시 실행할 수 있다. 재실행 시에는 해당 단계 검산기에 실제 성공한 하위 디렉터리를 준다.
- smoke의 내부 이름 B는 이전 공통 실행기의 후보 인자다. [smoke.plan.json](smoke.plan.json)의 B 해시는 이번 N이다. 주문은 M35의 기능 계약만 호출한다. 혼합 부하와 다른 과거 실험은 실행하지 않는다. grpc는 보강 예산에서 15초를 배정한 네 호출이다.
- 측정 결과는 환경과 실행마다 달라지며 새 결과가 저장된 판정과 바이트 단위로 일치할 필요는 없다. 이번 원본을 교체하거나 여러 실행의 시간을 따로 계산하지 않는다. [원래 계획](plan.json)과 [추가 계약](supplement.json), [gRPC 계획](grpc.plan.json), [전체 32구간](perf.plan.json)을 함께 참조한다.
- 보관할 비식별 자료를 먼저 선별한 뒤, 직접 만든 시험 프로세스가 종료됐는지 확인하고 이 셸이 만든 임시 작업 디렉터리만 정리한다. 일회용 인증서·키·계정과 실행 파일을 저장소에 넣지 않는다.
