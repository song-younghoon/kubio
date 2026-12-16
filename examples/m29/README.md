# 로컬 HTTPS에서 경로와 인증 세대 확인하기

고객 원점 1과 관리 원점 2가 같은 200을 보낸다. 이 실습은 두 원점이 실제로 받은 경로와 본문, 신원까지 확인한다. [입력 틀](Caddyfile.in)은 수동 TLS만 사용한다. 실습 도구가 루프백 포트, 하루짜리 시험 인증서, 합성 세션과 인증 서버를 마련한다. 세션과 신원 값은 메모리에서만 사용한다. 인증 서버는 실습 전용이다.

## 준비

저장소 루트에서 [설치 안내](../../docs/migrate-cli.md#설치와-첫-실행)에 따라 `cli`, `KUBIO`를 절대 경로로 준비한다. Linux, Bash, Python 3.11 이상, OpenSSL이 필요하다. HTTP/2 취소를 포함한 자동 실습에는 Python h2도 필요하다. [시험 환경](../../bench/results/m29/reproduce.md)을 사용하거나 다음처럼 새 환경에 준비한다.

```bash
set -euo pipefail
umask 077
python3 -m venv "$KUBIO_WORK/lab-python"
source "$KUBIO_WORK/lab-python/bin/activate"
python3 -m pip install h2==4.4.1
```

## 한 번에 실행

```bash
python3 -B examples/m29/demo.py --cli "$cli" --kubio "$KUBIO"
```

같은 명령에 `--dry-run`을 더하면 계획만 만든다. 계획과 비식별 수신 기록까지 남길 때는 아래처럼 새 경로를 지정한다.

```bash
result=$(mktemp -d "$KUBIO_WORK/life.XXXXXXXX")/report.json
lab=(python3 -B examples/m29/demo.py --cli "$cli" --kubio "$KUBIO" --output "$result")
"${lab[@]}" --dry-run
"${lab[@]}"
python3 -B tests/m29_life.py --audit "$result"
```

자동 실습은 세 입력을 각각 분석하고 두 번 변환한다. `kubio check`와 파일 권한·해시 검사를 거친 TOML을 그대로 사용한다. 동일 HTTP/1.1 연결의 다음 요청과 이미 시작한 SSE·인증 대기를 나눠 관찰한다. HTTP/2 취소와 인증 시한 만료, 종료 뒤 자원 회수도 검사한다. 실습이 끝나면 임시 인증서와 서버를 정리한다.

| 입력 | 자격 없는 `/api/health` | 승인된 `POST /api/orders` | 승인된 `POST /api/orders-new` |
|---|---|---|---|
| v1 | 인증 없이 200 | 1번 `/internal/orders` | `/api/*`에 해당 |
| v2 | 인증 후 403 | 2번 `/api/orders` | 2번 `/v2/orders` |
| v3 교체 거절 | 계속 403 | v2 유지 | 2번 `/v2/orders` |
| v1 복구 | 인증 없이 200 | 1번 `/internal/orders` | `/api/*`에 해당 |

## 단계별 실습

두 터미널 모두 저장소 루트에서 시작한다. 기존 설정과 분리된 새 디렉터리만 사용한다. 준비한 포트를 다른 프로세스가 먼저 사용하면 새 디렉터리에서 다시 시작한다.

**터미널 A**에서 다음 명령으로 세 Caddyfile을 생성한다. 마지막 줄이 출력한 명령을 **터미널 B**에서 실행하고 `Ready`를 기다린다. B에서 인증 서버와 두 업무 원점이 실행된다.

```bash
dir=$(mktemp -d "$KUBIO_WORK/routes.XXXXXXXX")
site="$dir/manual"
http=$(python3 -B examples/m29/demo.py --prepare "$site")
printf 'python3 -B examples/m29/demo.py --peers %q\n' "$site"
```

**터미널 A**에서 입력별 경로 순서와 인증 위치를 읽는다. 명시적으로 세션 입력과 HTTP 리스너를 지정한다.

```bash
opts=(--auth-input session --http-listen "$http")
for v in v1 v2 v3; do
    input="$site/$v.Caddyfile"
    "$cli" inspect "$input" "${opts[@]}"
    "$cli" convert "$input" "${opts[@]}" --kubio "$KUBIO" \
        --out "$site/$v.toml" --report "$site/$v.json"
    "$KUBIO" check -c "$site/$v.toml"
done

cfg="$site/site.toml"
cp "$site/v1.toml" "$cfg"
"$KUBIO" run -c "$cfg" &
pid=$!
```

서버가 준비되면 B에 `v1`을 입력한다. 공개 상태 확인, 승인된 고객·관리 요청과 거절된 주문의 응답을 확인한다. A에서 다음 명령을 실행한 뒤 B에 `v2`를 입력한다.

```bash
mv "$site/v2.toml" "$cfg"
"$KUBIO" reload -c "$cfg"
"$KUBIO" status -c "$cfg"
```

v3는 개별 검사에는 통과하지만 실행 중 변경할 수 없는 종료 유예 시간을 3초에서 4초로 바꾼다. A에서 이 변경의 거절을 확인한 뒤 B에 `rejected`를 입력한다. 상태의 `generation`은 2이고 경로도 v2 정책을 유지한다. 실패한 교체 후 디스크에는 거절된 파일이 남으므로 재시작 전에 검증된 파일을 되돌린다.

```bash
mv "$site/v3.toml" "$cfg"
if "$KUBIO" reload -c "$cfg"; then
    echo '예상과 달리 v3 교체 성공' >&2
    false
fi
"$KUBIO" status -c "$cfg"
```

A에서 보존해 둔 v1을 적용한다. B에 `restore`를 입력하면 세대 3에서 처음 경로와 공개 정책이 복원된 것을 볼 수 있다.

```bash
mv "$site/v1.toml" "$cfg"
"$KUBIO" reload -c "$cfg"
"$KUBIO" status -c "$cfg"
```

B에서 `quit`을 입력하고 A에서 실습 서버를 종료한다. 마지막 줄은 이 실습의 임시 디렉터리만 삭제한다.

```bash
"$KUBIO" stop -c "$cfg"
wait "$pid"
rm -r -- "$dir"
```
