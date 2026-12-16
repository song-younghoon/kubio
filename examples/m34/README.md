# 지금 정상인 사이트에서 놓친 경보 찾기

[운영자 절차](../../docs/operations.md) · [인증서 판정](../../docs/tls.md) · [실측과 한계](../../bench/M34.md) · [선택형 Prometheus 실습](monitor/README.md)

이미 Kubio 일반판과 시험 환경이 있으면 저장소 루트에서 한 명령으로 실행한다.

```bash
python3 -B examples/m34/demo.py --kubio "$KUBIO"
```

처음이라면 Linux에서 다음과 같이 준비한다. Rust 1.100.1과 uv를 사용한다.

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN PYTHONOPTIMIZE
source scripts/env.sh
export UV_CACHE_DIR="$KUBIO_WORK/uv"
uv venv --python 3.13 "$KUBIO_WORK/py"
uv pip install --python "$KUBIO_WORK/py/bin/python" -r tests/m23-requirements.txt
source "$KUBIO_WORK/py/bin/activate"
cargo build --release --locked
python3 -B examples/m34/demo.py --kubio "$KUBIO"
```

처음 몇 초는 조회를 멈추고 표준 오류 파이프를 채워 둔다. 첫 화면에 **현재 두 사이트 정상**과 `alpha.test`의 **주의 → 긴급 → 정상**이 함께 나온다. `why=imminent`는 만료 임박, `via manual_reload`와 새 버전은 수동 교체에 따른 해제다. 마지막 줄의 `previous_ms`는 같은 실행과 식별자에서 측정한 직전 등급의 지속 시간이다. 긴급 중에도 두 사이트에서 새 TLS 연결을 맺고 교체 후 새 지문과 이름을 확인한다. 이 구간에는 제공 불가 전환이 없다.

실습기는 [기존 설정 틀](../m33/manual.toml.in)로 루프백 포트와 임시 인증 기관을 준비한다. 개인 키와 소켓은 종료 시 삭제한다. 운영 설정, OS 신뢰 저장소, 공인 발급 및 외부 알림은 사용하지 않는다. 표준 오류의 바이트를 버리고 소유자 소켓의 독립적인 이력을 읽는다. 로그 누락 지표가 증가해도 그중 어느 사건이 누락됐는지는 알 수 없다.

## 실제 조회와 공백 처리

다른 셸에서 직접 확인할 때는 **이미 실행 중인** 서버의 설정 경로를 지정한다. 실습에서 생성한 임시 경로는 재사용할 수 없다.

```bash
kubio cert status -c site.toml --only-problems --check
kubio cert events -c site.toml --host alpha.test --limit 20
kubio cert events -c site.toml --json --limit 256
```

첫 JSON 조회는 `gap=initial`이다. 처음부터 추적했다는 보장은 없다. 반환된 보관 범위와 사건을 확인한 다음 응답의 `next_cursor`를 저장한다. 이후 같은 필터로 읽는다. 필터가 없으면 모든 이름을 추적한다.

```bash
kubio cert events -c site.toml --after "$cursor" --json
```

- `has_more=true`면 이번 결과를 처리하고 저장한 뒤 새 커서로 계속 읽는다. 일치하는 이름이 없을 때에도 검사한 전역 순번은 전진할 수 있다.
- 실습에서는 다른 이름의 반복 교체로 이력을 두 바퀴 넘게 채운다. **260~515**만 남으면 첫 커서 0 뒤의 259건을 잃었다. `--host alpha.test`에서 빈 목록이 나와도 그 기간에 장애가 없었다고 할 수 없다. `gap=overwritten`과 `missing`은 모든 사이트의 공백이다.
- 재시작 후 이전 커서로 읽으면 `gap=restart`이고 손실량은 `null`이다. 두 공백 모두 종료 코드가 4다. 먼저 공백을 기록하고 보관 중인 사건을 확인한다. 새 기준점을 명시적으로 잡으려면 `--after`를 빼고 같은 필터와 `--limit 256 --json`으로 다시 읽는다. 이 조회의 `next_cursor`를 저장한 뒤 그 다음 사건부터 추적한다. 실습은 새 실행의 첫 사건까지 검증한다.
- 잘린 응답·소켓 오류(3), 잘못된 인수·미래 커서(64), 저장 실패에는 마지막으로 안전하게 처리한 커서를 유지한다. 현재 상태 경보와 이력 공백은 독립적이다.

## 결과만 다시 확인하기

실제 서버를 띄우지 않고 당시 실습을 검산한다.

```bash
python3 -B examples/m34/demo.py --audit bench/results/m34/manual/manual.json
```

새 원장을 남길 때는 빈 위치에서 실행 계획을 먼저 저장한다.

```bash
out=$(mktemp -d "$KUBIO_WORK/m34.XXXXXXXX")
trial=(python3 -B examples/m34/demo.py --kubio "$KUBIO" --output "$out/manual.json")
"${trial[@]}" --dry-run
"${trial[@]}"
python3 -B examples/m34/demo.py --audit "$out/manual.json"
```

검산기는 시험 리프의 실제 유효 기간과 교체 명령의 시각, 세대별 설정 순서, 새 TLS 연결의 지문과 응답을 비교한다. 읽기 지연과 종료 중 관리 연결, 잘못된 인증서 묶음, 정책만 바꾼 해제, 같은 이름의 재추가, 커서 재사용과 중간 덮어쓰기도 확인한다. 이력 밖의 원인을 추정하거나 장기 안정성을 판정하지 않는다.
