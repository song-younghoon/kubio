# M19 재현

저장 결과의 재계산은 [판정 문서](../../M19.md)의 오프라인 명령을 쓴다. 아래는 **새 단기 실험**용이다. Git HEAD만으로 M18 제품을 만들 수 없다. 현재 제품 해시를 먼저 검산한다.

## 환경과 입력

[배포 절차](../../../docs/release.md)의 빌드 준비와 LLVM 준비를 끝낸 셸에서 실행한다. M18과 같은 6개 물리 코어와 SMT, cgroup v2 및 systemd 사용자 scope, 로컬 Caddy, Go, uv 또는 Python 3.13 가상 환경이 필요하다. 이번에는 `uv venv --python 3.13 "$KUBIO_WORK/venv"`와 `uv pip install --python "$KUBIO_WORK/venv/bin/python" -r tests/requirements.txt`를 썼다. 개인키를 포함한 시험용 인증서는 내보내지 않는다.

```bash
set -euo pipefail
export CADDY=/usr/bin/caddy
w="$KUBIO_WORK"
out=$(mktemp -d "$w/results.XXXXXXXX")
python3 -B bench/m18_verify.py | cmp - bench/results/m18/applied.json
python3 -B scripts/release.py prepare
python3 -B scripts/release.py baseline
python3 -B scripts/release.py instrument
python3 -B scripts/release.py lto
bash bench/build_m19tools.sh
cp "$w"/{inputs,training,A,I,L}.json "$out/"
PYTHONPATH=bench python3 -B - "$out" <<'PY'
import json,sys
from pathlib import Path
from experiment import digest
from m8 import work, openssl
from m19_report import RULES
d = Path(sys.argv[1])
plan = dict(rules=RULES,criteria=digest(Path('docs/Kubio_M19_Codex_Prompt.md')),
            limits=dict(train=35,smoke=25,screen=45,primary=135,follow=90),
            training=digest(d/'training.json'))
(d/'rules.json').write_text(json.dumps(plan,indent=2))
p=work()/'m8-certs'
p.mkdir(mode=0o700)
openssl(p)
PY
```

빌드 명령과 실제 적용한 rustc 인자는 [A](A.json)·[I](I.json)·[L](L.json)·[P](P.json)에 있다. 이번 실행에서 A/I/L은 자동화를 작성하는 동안 이 명령을 순서대로 먼저 실행하고 로그와 산출물을 같은 검증 함수로 읽었다. A의 맵은 별도 재링크 후 원본과 비교했다. 실행 당시 [빌드 도구](scored-tools/)에서 검증과 재개 처리를 강화한 최종 버전을 사용한다. 대상 코드 생성 플래그와 프로파일 형식은 같다.

## 학습과 채점

```bash
python3 -B scripts/release.py train --dry-run > "$out/train-plan.txt"
/usr/bin/time -f '%e' -o "$out/train.time" timeout -k 1s 33s python3 -B scripts/release.py train
python3 -B scripts/release.py merge
python3 -B scripts/release.py build
python3 -B scripts/release.py verify
cp "$w"/{train,profile,P,verified}.json "$out/"
cargo fmt --all -- --check
for mode in '' '--no-default-features'; do
  cargo clippy --locked --offline --workspace --all-targets $mode -- -D warnings
  cargo test --offline --locked --workspace $mode --no-run
done
cargo build --release --locked --offline --no-default-features
```

채점 중에는 다른 빌드나 부하를 실행하지 않는다. 단계별 출력은 새로 생성하며 이전 요약과 dry-run, 파일 해시를 함께 검증한다. 아래 함수의 두 번째 인자는 외부 타이머이며 강제 종료 1초를 추가 확보한다. 선별 결과가 주 실험의 X로 자동 고정된다. 주 실험 미달 시에도 두 필수 조건은 실행한다.

```bash
kubio_m19_cycle() {
    local phase="$1" bound="$2"
    local -a cmd=(python3 -B bench/m19.py --phase "$phase" --output "$out/$phase.json")
    "${cmd[@]}" --dry-run
    /usr/bin/time -f '%e' -o "$out/$phase.time" timeout -k 1s "${bound}s" "${cmd[@]}" 2>&1 |
        tee "$out/$phase.log"
    python3 -B bench/m19.py --output "$out/$phase.json" --replay > "$out/$phase-summary.json"
}
kubio_m19_cycle smoke 24
kubio_m19_cycle screen 44
kubio_m19_cycle primary 134
kubio_m19_cycle follow 89
```

중단한 부하는 기록과 경과 시간을 보존한다. 전체를 다시 실행하지 않는다. [보충 검사](post-plan.json)는 L1 잔여 예산이 9초 이상일 때만 수행한다. 컴파일은 사전에 끝내고 검사 대상과 동일한 소스를 사용한다.

```bash
cat bench/results/m19/post-plan.json
/usr/bin/time -f '%e' -o "$out/post.time" timeout -k 1s 8s bash -euc \
 'cargo test --locked --offline --workspace; cargo test --locked --offline --workspace --no-default-features'
python3 -B scripts/release.py rebuild --arm P
python3 -B scripts/release.py rebuild --arm A
python3 -B scripts/package.py "$w/export" --pgo
(cd "$w/export" && sha256sum -c SHA256SUMS)
KUBIO="$w/export/general/kubio" python3 -B tests/docs.py
python3 -B -m unittest discover -s bench -p 'test_*.py'
```

재빌드와 패키징은 이번에 선택한 P를 기준으로 적었다. M20에서 이 채점 파일을 쓰려면 새로 학습한 결과와 교체하지 말고 [번들 해시](m20.sha256)를 대조한다. 저장 프로파일만 쓰는 복구 절차는 [배포 문서](../../../docs/release.md)에 있다. 이전 평가 자료와 섞어 새 시료의 순위를 계산하지 않는다.
