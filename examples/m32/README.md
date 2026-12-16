# 인증서 교체 중 주문이 어디로 가는지 확인하기

[수동 인증서 두 쌍](manual.toml.in)과 [자동 갱신](orders.toml.in) 실습은 Kubio 고유의 TOML을 사용한다. 주소와 포트는 실행할 때 채운다. 모든 접속은 루프백으로 제한한다. Caddy, 실제 계정, 공인 인증서, OS 신뢰 저장소 변경은 필요 없다.

## 준비

Linux에서 저장소 루트로 이동한다. [빌드 안내](../../README.md)를 따라 Rust 1.100.1과 Python 환경을 준비한다. 수동 실습은 HTTP/3를 포함한 기본 빌드와 `aioquic`이 필요하다. 아래 명령은 실습 전용 디렉터리를 새로 만든다.

```bash
set -euo pipefail
unset KUBIO_WORK
source scripts/env.sh
cargo build --release --locked
uv venv --python 3.13 "$KUBIO_WORK/py"
uv pip install --python "$KUBIO_WORK/py/bin/python" -r tests/requirements.txt
source "$KUBIO_WORK/py/bin/activate"
```

## 수동 파일 교체와 복구

```bash
python3 -B examples/m32/demo.py --kubio "$KUBIO"
```

실습은 주 원점 A에서 503이 두 번 발생하면 이후 15초 동안 해당 실패를 각각 기억한다. 양쪽 `/ready`는 계속 정상이다. 운영자가 인증서 파일만 교체하면서 두 사이트의 리프 지문, 설정 세대, A의 제외 잔여 시간과 대기 원점 B의 주문 수신을 대조한다.

| 단계 | 관찰할 내용 |
|---|---|
| 최초 기동 | `manual.test`와 `second.test`는 각자 다른 수동 인증서를 사용한다. `localhost`는 Kubio의 로컬 CA를 사용한다. |
| 변경 준비 | 파일의 업무 원점 순서를 바꾸고 두 번째 사이트에 맞지 않는 키를 준비한다. 첫 번째만 유효해도 교체 명령은 실패하고 두 호스트의 기존 지문이 유지된다. SAN, 만료, 용도, 파일 누락, 체인, 정적 루트로 향하는 링크까지 총 7개 거절 조건을 확인한다. 정적 디렉터리에는 키가 아닌 무해한 표식만 만든다. |
| 파일 복구 | 두 쌍 모두 유효하게 준비한 뒤 재호출한다. 두 지문이 같이 바뀐다. 설정 세대는 그대로이며 기존 연결과 새 연결의 주문은 모두 B가 받는다. 거절된 주문은 전달되지 않는다. |
| 변경 없음 | 같은 파일을 다시 읽으면 `changed`는 0이다. 기존 WebSocket과 새 HTTP/3에서도 교체 결과를 확인한다. |
| 전체 교체 | `reload`를 호출한 뒤에야 변경한 원점 순서가 적용된다. 이전 파일을 복구하고 재호출하며 손상된 파일의 재시작 거절과 복구 후 정상 재시작도 확인한다. |

결과를 남길 때는 내용을 덮어쓰지 않도록 새 경로를 사용한다. 최초 실행 전에 계획이 저장된다. 두 번째 명령은 실제 실습을 한 번 실행한다. 마지막 명령은 기록을 오프라인에서 검산한다.

```bash
ledger="$KUBIO_WORK/manual.json"
trial=(python3 -B examples/m32/demo.py --kubio "$KUBIO" --output "$ledger")
"${trial[@]}" --dry-run
"${trial[@]}"
python3 -B examples/m32/demo.py --audit "$ledger"
```

실습은 시험용 개인 키와 인증서를 일회용 디렉터리에서 생성하고 정상 종료 시 제거한다. 원장에 공개 리프의 SHA-256 지문을 보존한다. 터미널에는 앞 16자리만 표시한다. 관리 상태와 새 연결에서 읽은 전체 지문, 원점별 주문 수신 기록이 일치해야 한다.

## 자동 갱신 실습

OpenSSL과 [Pebble 2.10.3 준비 절차](../../docs/tls.md#자동-검증)에 나온 도구 두 개가 추가로 필요하다. `PEBBLE`과 `CHALLTESTSRV`를 각 실행 파일의 절대 경로로 설정한다. 명령은 전용 DNS와 시험 인증 기관을 직접 시작한다. 인증 기관의 API와 새로 발급된 리프는 서로 다른 신뢰 루트로 검증한다.

```bash
python3 -B tests/m32_orders.py --kubio "$KUBIO" --dry-run
python3 -B tests/m32_orders.py --kubio "$KUBIO"
```

HTTP-01 검증으로 최초 발급과 자동 갱신을 실제로 수행한다. 기존 HTTP/2 연결의 SSE가 유지되는 동안 새 연결에서 바뀐 인증서와 대기 원점 B를 확인한다. 첫 실패가 만료되면 다시 A로 전달된다. [측정 기록과 재현 절차](../../bench/results/m32/reproduce.md)에서 추가 장애 시험을 확인할 수 있다.

TLS-ALPN-01과 발급 기관 중단·저장 실패·만료 후 자동 복구는 다음과 같이 별도로 확인한다. 약 1분 동안 시험용 기관 세 개를 격리해 사용한다.

```bash
trial=(python3 -B tests/m32_auto.py --kubio "$KUBIO" --output "$KUBIO_WORK/auto.json")
"${trial[@]}" --dry-run
"${trial[@]}"
python3 -B tests/m32_auto.py --audit "$KUBIO_WORK/auto.json"
```

## 실제 서버의 명령

운영 설정은 실습과 분리한다. 아래 `site.toml`은 실행 중인 서버와 같은 설정 파일을 가리킨다. 수동 인증서에 사용할 경로는 이미 적용된 설정이 정한다. 인증서와 키의 원본을 안전한 위치에 짧게 보관하고, 새 파일의 권한과 쌍을 확인해 준비한다.

```bash
"$KUBIO" status -c site.toml
"$KUBIO" cert reload -c site.toml
"$KUBIO" status -c site.toml
"$KUBIO" metrics -c site.toml
```

교체가 거절되면 실행 중인 서버를 유지한다. 오류가 난 사이트 번호와 사유 코드를 확인하고 이전 인증서·키를 함께 복원한다. `kubio check -c site.toml`로 디스크 설정을 검사하고 `cert reload`를 다시 호출한다. 새 전체 TLS 핸드셰이크에서 지문과 발급 체인을 확인한 뒤 재시작을 검토한다. 별도 설정 변경이 남아 있다면 전체 `reload` 전에 그 변경까지 검토한다. 이미 맺은 연결과 세션 재개에는 별도 보안 대응이 필요하다. [인증서 운영 안내](../../docs/tls.md)를 함께 참고한다.
