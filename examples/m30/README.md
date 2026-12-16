# 로컬 HTTPS에서 주문의 원점과 복구 확인하기

[입력 틀](Caddyfile.in)은 수동 TLS 사이트의 `/api/orders`에만 세션 인증을 적용한다. [실습 도구](demo.py)가 일회용 CA와 인증서, 인증 서버, 업무 서버를 준비한다. 모든 연결은 루프백에서 이루어진다. 실습용 인증 서버는 스크립트가 메모리에서 만든 요청만 처리한다. 운영 토큰이나 주문을 넣지 않는다.

저장소 루트에서 Bash, Python 3.11 이상, OpenSSL을 사용한다. 자동 비교에는 M30 시험에 고정한 `/usr/bin/caddy` 2.11.9가 필요하다. [검증 환경과 빌드 방법](../../bench/results/m30/reproduce.md)에서 두 실행 파일을 준비한다. 아래에서는 `dist/m30`을 사용한다.

```bash
set -euo pipefail
source scripts/env.sh
umask 077
cli="$PWD/dist/m30/kubio-migrate"
KUBIO="$PWD/dist/m30/kubio"
```

## 한 번에 실행

```bash
python3 -B examples/m30/demo.py --cli "$cli" --kubio "$KUBIO"
```

먼저 판정 계획을 만들고 Caddy와 Kubio를 차례로 실행한다. Kubio는 같은 입력을 두 번 변환해 해시와 권한, 실제 설정 검사 결과를 확인한 뒤 기동한다. `C`가 Caddy, `K`가 Kubio다. 각 행의 A·B·C·D는 해당 구간에서 각 원점이 받은 **업무 POST 수**다. D는 별도 Basic 분기에만 등장한다. 인증 GET과 점검 GET은 업무 건수에서 제외한다.

| 세 원점 순환 구간 | A | B | C | 예상 클라이언트 결과 |
|---|---:|---:|---:|---|
| healthy | 4 | 4 | 4 | 200 × 12 |
| deny-interleaved | 2 | 2 | 2 | 200 × 6, 403 × 3 |
| exclude-B | 6 | 0 | 6 | 200 × 12 |
| all-down | 0 | 0 | 0 | 승인 후 503 |
| all-down-denied | 0 | 0 | 0 | 403 |
| B-only | 0 | 3 | 0 | 200 × 3 |
| return | 4 | 4 | 4 | 200 × 12 |
| switch-first | 4 | 0 | 0 | Kubio 세대 2에서 A 우선 |
| rollback | 2 | 2 | 2 | Kubio 세대 3에서 순환 복원 |

`POST /api/orders?view=full`마다 인증 원점은 본문 없는 `GET /verify?view=full`을 받고 원래 요청 URI를 확인한다. 거절 시 모든 업무 원점의 수신은 0건이다. 승인되고 원점이 가용하면 `POST /internal/orders?view=full` 한 건에서 본문·사용자·그룹 일치와 자격 제거를 대조한다. `/ready` 점검 응답이 끝나고 관측 가능한 상태가 바뀐 구간을 구분한다. 전환 중 실행을 시작한 주문의 처리 결과는 해당 서비스에서 확인해야 한다.

재검산용으로 남기려면 새 디렉터리에서 계획을 고정하고 같은 경로로 실행한다. `.receipts.json.gz`에 클라이언트·인증·업무·점검 기록이 분리돼 있다. `--audit`은 원점별 수신과 HTTP 응답으로 결과를 다시 계산한다.

```bash
result=$(mktemp -d "$KUBIO_WORK/distribution.XXXXXXXX")/result.json
trial=(python3 -B examples/m30/demo.py --cli "$cli" --kubio "$KUBIO" --output "$result")
"${trial[@]}" --dry-run
"${trial[@]}"
python3 -B examples/m30/demo.py --audit "$result"
```

## 직접 설정을 교체해 보기

두 터미널을 저장소 루트에서 연다. A에서 아래를 실행하고 출력된 한 줄을 B에서 실행한다. B에서 단계 이름을 묻는 동안 인증 서버와 원점 세 개가 대기한다. 준비한 포트가 사용 중이면 해당 서비스를 건드리지 말고 새 디렉터리에서 준비한다.

```bash
dir=$(mktemp -d "$KUBIO_WORK/orders.XXXXXXXX")
site="$dir/lab"
http=$(python3 -B examples/m30/demo.py --prepare "$site")
printf 'python3 -B examples/m30/demo.py --peers %q\n' "$site"
```

A에서 두 입력을 분석한다. `--auth-input session`으로 확인하는 입력·제거 조건은 [이식 안내](../../docs/migrate-cli.md)에서 확인한다. `--http-listen`은 Kubio의 HTTP 이동 리스너다. 준비 단계에서 고른 루프백 주소만 지정한다.

```bash
opts=(--auth-input session --http-listen "$http")
for stem in Caddyfile standby.Caddyfile; do
    input="$site/$stem"
    "$cli" inspect "$input" "${opts[@]}"
    "$cli" convert "$input" "${opts[@]}" --kubio "$KUBIO" \
        --out "$input.toml" --report "$input.json"
    "$KUBIO" check -c "$input.toml"
done
cfg="$site/site.toml"
cp "$site/Caddyfile.toml" "$cfg"
"$KUBIO" run -c "$cfg" &
pid=$!
```

B에서 `healthy`, `exclude-B`, `all-down`, `all-down-denied`, `B-only`, `return`을 한 줄씩 입력해 수신표와 대조한다. 각 단계 후 A에서 `"$KUBIO" status -c "$cfg"`로 가용 상태를 확인할 수 있다.

A에서 두 원점 중 첫 정상 원점을 우선하는 정책을 적용한 뒤 B에 `switch-first`를 입력한다.

```bash
mv "$site/standby.Caddyfile.toml" "$cfg"
"$KUBIO" reload -c "$cfg"
"$KUBIO" status -c "$cfg"
```

A에서 보관했던 원본 설정을 복구한 뒤 B에 `rollback`을 입력한다. 새 세대에서 다시 세 원점이 업무를 받는다.

```bash
mv "$site/Caddyfile.toml" "$cfg"
"$KUBIO" reload -c "$cfg"
"$KUBIO" status -c "$cfg"
```

B에서 `quit`을 입력한 뒤 A에서 실습 서버와 생성한 디렉터리를 정리한다.

```bash
"$KUBIO" stop -c "$cfg"
wait "$pid"
rm -r -- "$dir"
```
