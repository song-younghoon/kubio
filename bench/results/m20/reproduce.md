# Kubio M20 재현과 검산

[실행 지침](../../../docs/Kubio_M20_Codex_Prompt.md) · [결산](../../M20.md) · [오프라인 HTML](../../M20.html) · [검사 기록](../../../docs/verification/m20-linux-x86_64.txt)

## 저장된 측정 검산

저장소 루트에서 실행한다. Python 표준 라이브러리로 원본과 두 산출물을 확인한다. 실행 파일, 네트워크, 루트 권한, 재학습이 필요하지 않다.

```bash
set -eo pipefail
sha256sum -c bench/results/m20/SHA256SUMS --quiet
python3 -B bench/m20_audit.py --check
python3 -B bench/m20_present.py bench/results/m20/summary.json --output bench --check
```

각 단계의 `.plan.json`은 부하 전 잠근 입력과 시료 순서다. `.dry`는 예상 시간과 순서, `.log`는 진행과 잔여 시간, `.time`은 Python 시작과 정리까지 포함한 외부 경과 초다. `L1.json`부터 `L3.json`까지 메타데이터, 이전 원본 해시, 행 해시, 순서, 중복, 종료, 역할별 자원, 응답과 예약 장부, 원점 카운터, 소켓 및 지연 히스토그램을 대조한다. `meta.templates`는 포트·임시 폴더를 치환한 공통 설정이다. 실제 명령과 설정 전문은 각 `rows[].command`, `files`, `driver_command`에 있다. `start.txt`와 `initial.sha256`은 작업 전 상태다. 해시에는 보존 대상인 기존 로컬 배포 디렉터리도 포함된다. 기존 파일 중 갱신한 안내 문서 4개의 차이는 [handbook.patch](handbook.patch)에 보존했다. `SHA256SUMS`는 이번 결과 및 도구의 해시다.

`notes.json`에는 이 세 원본에만 적용하는 해석과 구성 설명을 넣었다. 본측정 시료 85개와 직결 6개가 `samples.csv`와 `summary.json`에 들어간다. L1은 채점에서 제외한다. 재생성이 필요할 때 두 Python 명령의 `--check`를 뺀다. 검산은 두 보고서의 모든 셀과 그래프를 원본에서 다시 생성한 결과와 대조한다. 다른 실험에 기존 해석을 잘못 붙이면 해시 검사에서 거부한다.

## 새 측정 준비

원본과 분리한 빈 디렉터리에서 같은 캠페인을 새로 시작할 때만 아래를 사용한다. M20은 이미 끝났다. 채점 중 빌드·프로파일링·다른 부하를 병행하지 않는다. Linux x86_64, 6개 물리 코어와 SMT, cgroup v2 및 사용자 systemd scope, taskset, prlimit, GNU time과 timeout, openssl, git, Go, Rust stable, Python 3.13, uv가 필요하다. 기준 버전은 L1의 `meta.env`에 있다. Caddy는 이 호스트의 `/usr/bin/caddy`를 썼다. 보유본이 없으면 CADDY를 해제하고 products.py가 작업 폴더에 고정 배포판을 받도록 한다. 제품·도구 해시가 다른 실행은 별도 기록한다.

```bash
set -eo pipefail
unset KUBIO_WORK NGINX TRAEFIK
source scripts/env.sh
export CARGO_HOME="$KUBIO_WORK/cargo" UV_CACHE_DIR="$KUBIO_WORK/uv-cache"
export PYTHONDONTWRITEBYTECODE=1 CADDY=/usr/bin/caddy
uv venv --python 3.13 "$KUBIO_WORK/venv"
uv pip install --python "$KUBIO_WORK/venv/bin/python" -r tests/requirements.txt
export PATH="$KUBIO_WORK/venv/bin:$PATH"
report_dir=$(mktemp -d "$KUBIO_WORK/m20-results.XXXXXXXX")
out="$report_dir/results/m20"
mkdir -p "$out"
printf 'KUBIO_WORK=%s\nout=%s\n' "$KUBIO_WORK" "$out"
(cd dist/m19 && sha256sum -c SHA256SUMS --quiet)
python3 -B bench/verify_m19.py --bundle dist/m19 | cmp - bench/results/m19/decision.json
python3 -B bench/products.py
bash bench/build_m20tools.sh
PYTHONPATH=bench python3 -B - <<'PY'
from m8 import openssl, work
directory = work()/'m8-certs'
directory.mkdir(mode=0o700)
openssl(directory)
PY
```

K와 P는 각각 `dist/m19/general/kubio`, `dist/m19/pgo/kubio`로 고정한다. 환경 변수 KUBIO가 가리키는 별도 빌드는 채점에 쓰지 않는다. 번들이 없다면 [M19 배포 절차](../../../docs/release.md)와 보존한 병합 프로파일을 확인한다. P를 다른 파일로 대체하지 않는다. C·N·T는 [products.py](../../products.py)에서 실행 파일과 릴리스 식별자를 검증한다. 새 인증서와 임시 경로는 독립 실행마다 달라진다. 개인키는 보존하지 않는다.

## 단기 실행

프로필별로 먼저 계획을 저장한다. 같은 옵션으로만 본 실행이 가능하다. 실제 M20은 `out`으로 이 디렉터리를 썼고 `tee`로 진행 로그를 저장했다. 시료마다 서버 한 제품, 원점 하나와 발생기 하나를 새로 시작한다. 루프백 시험 외에는 연결하지 않는다.

```bash
m20_stage() {
    local profile=$1 phase=$2 timeout_s=$3
    local args=(--profile "$profile" --output "$out/$phase.json")
    python3 -B bench/m20.py "${args[@]}" --dry-run | tee "$out/$phase.dry"
    /usr/bin/time -f %e -o "$out/$phase.time" timeout -k 1s "${timeout_s}s" \
        python3 -B bench/m20.py "${args[@]}" | tee "$out/$phase.log"
}
m20_stage smoke L1 29
m20_stage quick L2 179
m20_stage standard L3 599
```

- 단계별 상한은 30 / 180 / 600초다. 내부 시계로 단계당 4초를 정리에 남긴다. SIGTERM 뒤 1초면 외부 timeout도 종료한다. 시료별 예열과 본 측정은 L1 0.5+1초, L2 1+2초, L3 2+8초다. L1에서 기능을 확인한 뒤 L2를 시작한다. L3 계획은 L2의 가장 긴 시료 준비·정리 실측에 0.35초를 더하되 최소 0.7초로 잡는다. 축소는 미리 고정한 조건 묶음에만 적용한다. 실제로 이관된 단기 조건은 없다.
- L2는 직결 후 조건별 시작 제품을 회전하고 2회차에는 역순으로 측정한다. L3는 시드 20261215, HFS / FSH / SHF 순환이다. 조건마다 다섯 제품의 3회 평균 위치가 3번째가 되도록 고정했다. K/P와 K/N 모두 선후가 바뀐다. 모든 표는 중간에 실행 순서가 달라도 같은 블록끼리 비교한다.
- 원본은 매 시료 뒤 원자적으로 교체한다. 예외가 발생한 시료는 `failure`와 부분 증거에 남긴다. 가짜 0 RPS를 만들거나 재시도하지 않는다. 단계가 정상적으로 중단되어 `interruptions`에 부분 자료와 누적 경과가 남았을 때만 원래 명령의 계획과 실행 양쪽에 `--resume`을 붙인다. 환경·해시·부팅·인증서·순서·직전 단계와 남은 시간을 확인한다. 강제 종료로 사용 시간이 불명확하거나 완료된 단계는 재개를 거부한다. 재개할 때 기존 로그와 외부 시간 파일을 보존하고 외부 timeout에서도 이미 쓴 시간을 빼고 각 실행의 실측 초를 합산한다. 이번에는 중단이나 재개가 없었다.
- 새 결과는 `PYTHONPATH=bench python3 -B -c 'from pathlib import Path; import sys,m20_audit as a; print(a.load(Path(sys.argv[1]))[2:])' "$out"`으로 검산한다. 새 `notes.json`에는 출력된 `raw_sha256` 해시 매핑과 새 관측의 `date`, `analysis`, `limit`, `environment`, `policy`를 넣는다. `python3 -B bench/m20_audit.py --root "$out"`, `python3 -B bench/m20_present.py "$out/summary.json" --output "$report_dir"` 명령으로 생성한다. 보고서의 상대 링크를 유지하려면 `out`을 새 보고서 디렉터리 아래 `results/m20`에 둔다. 결과만 보존하고 시험 인증서와 빌드는 정리한다.
- [L4 절차](../../../docs/m20-extended.md)는 완전히 별도다. M20의 단기 명령에서는 실행하거나 예약하지 않는다.

## 추가 오프라인 검사

실행 도구와 테스트는 `source scripts/env.sh`로 준비한 셸에서 검사한다. 먼저 가상 환경에 테스트 의존성을 설치한다. 브라우저 검사에는 로컬 Chrome과 Playwright 1.66.0이 필요하다. HTML을 읽는 데는 별도 도구가 필요 없다.

```bash
python3 -B -m unittest discover -s bench -p 'test_m20*.py'
uv pip install --python "$KUBIO_WORK/venv/bin/python" playwright==1.66.0
python3 -B bench/m20_browser.py "$KUBIO_WORK/browser"
```
