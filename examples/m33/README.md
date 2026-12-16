# TLS 만료 경보와 복구를 직접 확인하기

[운영자 절차](../../docs/operations.md#인증서-경보를-받았을-때) · [판정식](../../docs/tls.md#경보-판정) · [M33 측정 결과](../../bench/M33.md)

세 실습은 서로 독립적이다. Linux x86_64의 저장소 루트에서 시작한다. Rust 1.100.1, Python 3.13과 OpenSSL을 사용한다. 시험은 임시 경로와 루프백만 사용한다. 실습에 운영 설정이나 실제 인증서를 넣지 않는다.

```bash
set -euo pipefail
unset KUBIO_WORK RUSTUP_TOOLCHAIN PYTHONOPTIMIZE
source scripts/env.sh
w=$KUBIO_WORK
export UV_CACHE_DIR="$w/uv"
uv venv --python 3.13 "$w/py"
uv pip install --python "$w/py/bin/python" -r tests/m23-requirements.txt
source "$w/py/bin/activate"
cargo build --release --locked
```

## 수동 인증서 실습

```bash
python3 -B examples/m33/demo.py --kubio "$KUBIO"
```

[설정 틀](manual.toml.in)의 HTTP·HTTPS 포트와 일회용 CA, 두 쌍의 파일을 실습기가 준비한다. 시작 후 조회를 멈춰도 A의 잔여 6초·3초·0초에 각각 주의·긴급·제공 불가 사건이 남는다. 이때 새 A 연결은 거절되고 B는 검증을 통과한다. 한 쌍의 키를 잘못 넣어 일괄 교체가 거절되는지 확인한다. 이어서 임박한 A로 서비스를 살리고, 마지막에 긴 리프로 바꿔 경보 해제와 실제 연결을 확인한다. 약 10초가 걸린다. 종료하면 키와 소켓은 삭제된다.

서버를 띄우지 않고 당시 관측만 재검산하려면 다음 명령을 쓴다.

```bash
python3 -B examples/m33/demo.py --audit bench/results/m33/manual/manual.json
```

## 자동 갱신 장애 실습

[재현 안내의 Pebble 준비](../../bench/results/m33/reproduce.md#pebble-준비)만 추가한다. 시험 전용 디렉터리와 전용 DNS를 쓰고, 공인 CA 기본값으로는 실행하지 않는다. 약 41초 동안 조기 복구·만료 후 복구·저장 실패를 함께 시험한다.

```bash
trial=(python3 -B tests/m33_auto.py --kubio "$KUBIO" --output "$w/auto.json")
"${trial[@]}" --dry-run
"${trial[@]}"
python3 -B tests/m33_auto.py --audit "$w/auto.json"
```

결과의 `observed.late.timeline`에서 위험 전환·예약 여유·실제 재시도·게시·해제와 클라이언트 검증 시각을 따로 본다. 남은 초와 재시도 여유가 다르면 서버가 제공 가능한 동안 먼저 조치한다.

## 수집과 경보 실습

별도 셸에서 [모니터링 안내](monitor/README.md)를 따른다. 규칙만 시험하거나 실제 Kubio, node_exporter와 Prometheus를 연결할 수 있다. 수집 사이에 지나가는 긴급 상태와 수집기가 멎은 상태를 각각 재현한다. 외부 알림 수신처는 없다.
