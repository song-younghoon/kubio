# 주문 응답으로 원점 제외와 복귀 확인하기

[입력 틀](Caddyfile.in)에서 주문은 A를 우선하고 A를 제외한 동안 B로 간다. 두 원점 모두 `GET /ready`에 200을 반환한다. 한 원점이 2초 안에 503을 두 번 반환하면 두 번째 503은 고객에게 그대로 돌아간다. 다음 주문부터 원점이 바뀐다.

## 한 명령으로 관측하기

저장소 루트에서 [빌드 절차](../../docs/migrate-cli.md#설치와-첫-실행)에 따라 M31 일반판 `$KUBIO`와 이식 도구 `$cli`를 준비한다. 실습 장치는 Linux, Python 3.11 이상, OpenSSL과 고정 참조판 `/usr/bin/caddy` 2.11.9를 사용한다. 인증서와 키는 루프백 실습용으로 생성하고 시스템 신뢰 저장소는 건드리지 않는다. 외부 계정이나 주문은 넣지 않는다.

```bash
python3 -B examples/m31/demo.py --kubio "$KUBIO" --cli "$cli"
```

`C`는 Caddy, `K`는 Kubio다. 각 줄에 사례, 연결 내 주문 번호, 해당 세대 시작점부터 보낸 시각(ms), HTTP 상태, 응답을 준 업무 원점 순으로 표시한다. `off`는 수동 정책 세 줄을 생략한 대조군이다. Kubio에서는 그 연결을 유지한 채 `apply`로 정책을 적용하고 두 원점을 모두 제외한다. 두 원점의 실패가 만료된 뒤 `rollback`에서 원본을 복원한다. 이어 `orders`와 `refail`을 같은 두 서버에서 독립적으로 재생한다.

| 예정 시각 | 주문 결과 | A의 유효 실패 수 | 확인할 점 |
|---:|---|---:|---|
| 0ms | A 503 | 1 | B 수신 0건 |
| 300ms | A 200 | 1 | 성공해도 첫 실패 유지 |
| 800ms | A 503 | 2 | 이번 주문 재전송 0건 |
| 1,200ms | B 200 | 2 | 정상 점검만으로 A가 복귀하지 않음 |
| 2,400ms | A 200 | 1 | 첫 실패만 만료 |
| 3,200ms | A 200 | 0 | 두 번째 실패도 만료 |

`off`에서는 여섯 요청 모두 A가 받는다. `refail`에서는 2,400ms에 A가 다시 503을 반환해 2,550ms의 주문이 B로 간다. 표의 횟수는 기대값이다. Kubio에서는 관리 소켓의 관측값과 대조한다. Caddy에서는 실패 시각으로 예측하고 후속 주문이 실제로 간 원점으로 검사한다.

전체 비교를 할 때는 새 출력 경로에서 계획을 먼저 만든다. 사전 계획에 고정한 지연 허용치는 110ms이고 만료 경계에는 45ms의 여유를 둔다. 불확정 표본이 있으면 원장을 보존하고 해당 조건의 판정을 유보한다.

```bash
result=$(mktemp -d "$KUBIO_WORK/orders.XXXXXXXX")/windows.json
trial=(python3 -B examples/m31/demo.py --kubio "$KUBIO" --cli "$cli" --output "$result")
"${trial[@]}" --dry-run
"${trial[@]}"
python3 -B examples/m31/demo.py --audit "$result"
```

## 직접 설정을 교체해 보기

두 터미널을 저장소 루트에서 연다. 첫 번째 터미널에서 아래를 실행하고 표시된 한 줄을 두 번째 터미널에서 실행한다. 두 번째 터미널에서 `off`를 묻는 동안에는 Enter를 누르지 않는다. 장치는 인증 서버와 두 업무 원점을 루프백에서 대기시킨다. 포트가 이미 사용 중이면 그 서비스를 중단하지 말고 새 디렉터리에서 다시 준비한다.

```bash
set -euo pipefail
umask 077
work=$(mktemp -d "$KUBIO_WORK/manual.XXXXXXXX")
site="$work/site"
http=$(python3 -B examples/m31/demo.py --prepare "$site")
printf 'python3 -B examples/m31/demo.py --peers %q\n' "$site"
```

첫 번째 터미널에서 두 입력을 검사하고 수동 편집 없이 기동한다. `--auth-input session`은 [세션 위임 조건](../../docs/migrate-cli.md#외부-인증-이식)을 확인한 경우에만 선택한다.

```bash
opts=(--auth-input session --http-listen "$http")
for name in off orders; do
    src="$site/$name.Caddyfile"
    "$cli" inspect "$src" "${opts[@]}"
    "$cli" convert "$src" "${opts[@]}" --kubio "$KUBIO" \
        --out "$site/$name.toml" --report "$site/$name.json"
    "$KUBIO" check -c "$site/$name.toml"
done
cfg="$site/site.toml"
cp "$site/off.toml" "$cfg"
"$KUBIO" run -c "$cfg" &
pid=$!
```

두 번째 터미널에서 Enter를 눌러 `off` 결과를 본다. 다음 단계 `orders`를 묻는 동안 첫 번째 터미널에서 정책을 적용한다.

```bash
mv "$site/orders.toml" "$cfg"
"$KUBIO" reload -c "$cfg"
"$KUBIO" status -c "$cfg"
```

두 번째 터미널에서 Enter로 `orders`, `refail`, `all-down`을 차례로 실행한다. 진행 중 첫 번째 터미널에서 `"$KUBIO" status -c "$cfg"`를 다시 실행한다. `passive_policies`에서 두 대상이 있는 업무 풀을 찾아 A와 B의 `failures`, `excluded`, `remaining_ms`를 확인한다. 남은 시간은 조회할 때마다 달라진다. 두 원점 모두 제외되면 승인 요청은 503, 거절 요청은 403이고 두 요청 모두 업무 수신이 없다.

`rollback`을 묻는 동안 첫 번째 터미널에서 이전 파일을 복원한다. 두 번째 터미널에서 Enter를 눌러 A의 503 두 번 뒤에도 다음 주문이 A로 가는지 확인한다.

```bash
mv "$site/off.toml" "$cfg"
"$KUBIO" reload -c "$cfg"
"$KUBIO" status -c "$cfg"
```

이 절차는 단계마다 새 TLS 연결을 연다. 자동 시험은 같은 연결의 새 요청에 바뀐 정책이 적용되는지도 검사한다. 교체 전에 시작한 요청은 이전 세대에 남을 수 있다. 응답 전에 연결이 끊겼다면 실제 주문 처리 여부를 업무 저장소에서 확인한다. [장애 대응 절차](../../docs/operations.md)를 따른다.

마지막으로 첫 번째 터미널에서 실습 서버를 중지하고 실습 디렉터리만 정리한다.

```bash
"$KUBIO" stop -c "$cfg"
wait "$pid"
rm -r -- "$work"
```
