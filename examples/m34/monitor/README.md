# 수집 사이에 끝난 긴급 상황을 찾기

[짧은 이력 실습](../README.md) · [현재 상태 수집](../../m33/monitor/README.md) · [추가 규칙](alerts.yml) · [운영 절차](../../../docs/operations.md)

`KubioCertificateRecentEntry`를 받으면 서버 소유자 계정에서 아래 명령을 실행한다. 경보는 **최근 수집에서 긴급 또는 제공 불가 진입을 발견했다**는 뜻이다. 이미 정상으로 돌아왔을 수 있다. 첫 명령으로 당시 이름과 원인을 찾고 두 번째 명령으로 현재 상태를 확인한다.

```bash
kubio cert events -c site.toml --limit 256
kubio cert status -c site.toml --only-problems --check
```

이력만 읽는 데는 Prometheus나 이 수집기가 필요 없다. 이 예제는 소유자 소켓을 쓰는 [M33 수집기](../../m33/monitor/collect.py)와 [M34 소비기](collect.py)를 독립적으로 실행하고 두 결과를 로컬 node_exporter에 전달한다. Kubio에 관리 포트를 열지 않는다.

## 직접 확인

저장소 루트에서 [M33 도구 준비](../../m33/monitor/README.md#도구-준비와-오프라인-검사)를 마친 같은 셸에서 실행한다. Python 3.13, OpenSSL, 잠금 파일로 빌드한 M34 일반판과 `PROMETHEUS`, `NODE_EXPORTER`, `PROMTOOL` 환경 변수가 필요하다.

```bash
cargo build --release --locked
m=$PWD/examples/m34/monitor
"$PROMTOOL" check config "$m/prometheus.yml"
"$PROMTOOL" test rules "$m/rules.test.yml"
python3 -B "$m/test_collect.py"

trial=(python3 -B "$m/trial.py" --kubio "$KUBIO" --output "$w/history-trial.json")
"${trial[@]}" --dry-run
"${trial[@]}"
python3 -B "$m/trial.py" --audit "$w/history-trial.json"
```

실습은 일회용 루트와 1일 리프로 실제 새 연결을 검증한다. 정책 변경 중 수집하는 대조군, 두 수집 사이에 끝난 긴급 상태, 소켓 실패, 260회 전환과 프로세스 재시작을 각각 만든다. 처음에는 현재·최근 경보가 함께 뜨고, 두 번째에는 최근 경보만 뜬다. 260회 전환에서 보관 범위를 벗어난 4건의 이름과 등급을 복원하지 않는다. 남은 256건 중 긴급 진입 128건을 집계하고 공백 경보를 확인한다. 실습에서만 스크레이프·규칙 평가 주기를 250ms, 최근 관측 창을 3초로 줄인다. 외부 통지는 보내지 않는다.

## 한 서비스에 연결

경로를 운영자가 관리하고, 서비스당 전용 상태 디렉터리와 exporter 디렉터리를 하나씩 쓴다. 아래는 같은 사용자로 확인하는 예다. `cfg`는 실행 중인 서비스의 설정 경로다. 장기 운용에서는 `$w` 대신 재부팅 후에도 유지되는 소유자 전용 경로에 상태를 둔다.

```bash
cfg=/path/to/site.toml
dir="$w/textfile"
state="$w/history"
mkdir -m 700 "$dir" "$state"
current=(python3 -B "$PWD/examples/m33/monitor/collect.py" --kubio "$KUBIO" -c "$cfg" --directory "$dir")
recent=(python3 -B "$m/collect.py" --kubio "$KUBIO" -c "$cfg" --directory "$dir" --state "$state")

# 첫 설치에서만 사용한다.
"${recent[@]}" --init

# 이후 스케줄러로 10초마다 차례로 실행한다. 각각의 실패를 감시한다.
"${current[@]}" || echo 'current collection failed' >&2
"${recent[@]}" || echo 'history collection failed' >&2
```

첫 설치는 현재 이력 끝에 기준점을 두며 기존 사건을 새로 세지 않는다. 이전 내역은 설치 전에 CLI로 확인한다. 평상시 `--init` 없이 호출한다. 두 수집기가 같은 출력 디렉터리를 잠그므로 동시에 시작하면 하나가 실패할 수 있다. 별도 프로세스로 다음 두 명령을 실행한다.

```bash
"$NODE_EXPORTER" --collector.disable-defaults --collector.textfile \
  --collector.textfile.directory="$dir" --web.disable-exporter-metrics \
  --web.listen-address=127.0.0.1:19100
"$PROMETHEUS" --config.file="$m/prometheus.yml" --storage.tsdb.path="$w/tsdb" \
  --web.listen-address=127.0.0.1:19090
```

상태 디렉터리는 0700, `history.json`은 0600이다. exporter 계정을 분리하면 `$dir`만 소유자가 쓰고 exporter 그룹이 읽는 2750 디렉터리로 준비한다. 결과 파일은 이때 0640, 기본 0600이다. exporter에 설정·키·소켓·상태 파일 접근 권한을 주지 않는다.

## 경보와 복구

| 경보 | 확인할 사항 |
|---|---|
| M33 현재 위험과 수집 중단 | [기존 규칙](../../m33/monitor/alerts.yml)을 유지한다. M33 수집 실패와 로그 누락은 아래 공백과 별개다. |
| `KubioCertificateRecentEntry` | 진입한 등급을 `kind`에서 확인한다. 최근 5분 안에 소비기가 새로 발견한 등급별 진입이다. 실제 사건의 시각은 CLI에서 확인한다. |
| `KubioCertificateHistoryGap` | `overwritten`이면 이전 커서 다음부터 일부가 덮였다. `restart`이면 실행이 달라졌으며 손실 수를 모른다. 두 경우 모두 남은 사건을 집계하고 새 끝에서 계속한다. 전체 보관량은 모든 사이트 합계 256건이다. |
| `KubioHistoryConsumerMissing` | 조회 실패, 표본 없음, 미래 시각, 마지막 성공 후 30초 초과, exporter 또는 파일 수집 오류다. 소켓과 두 디렉터리의 권한·여유 공간·스케줄러를 확인하고 성공한 새 표본이 도착하면 해제된다. |

최근 진입과 공백은 마지막 발견을 게시한 후 300초가 지나면 해제된다. 두 경보는 소비기 오류와 동시에 나타날 수 있다. 해제가 과거 공백 복구나 현재 정상 상태를 입증하지 않는다. `kubio_history_entries_total`의 `critical`, `unavailable`은 읽은 진입 건수다. `kubio_history_gaps_total`의 `restart`, `overwritten`은 공백을 발견한 횟수다. `*_observed_seconds`는 발견을 게시한 Unix 시각이다. 이름과 순번을 메트릭에 넣지 않는다. Prometheus 수집 자체가 관측 창보다 오래 멈추면 최근 경보를 놓칠 수 있다. 시계가 어긋나면 경보 시각도 달라진다.

소비기는 필터 없이 256건까지 한 번에 읽고 종료 코드, 실행, 보관 경계와 순번을 검사한다. 조회 제한은 4초다. 실패 시 커서를 유지하고 가능하면 실패 표본을 게시한다. 성공하면 기존 커서와 새 커서·누계 후보를 소유자 파일에 먼저 저장한다. 이어서 절대 누계만 담은 `kubio_history.prom`을 원자적으로 교체한 뒤 커서를 확정한다. 교체 전에 중단됐다면 다음 호출이 미완료 후보를 같은 누계로 게시하고 그때부터 경보 창을 시작한다. 이미 출력 파일이 후보와 일치하면 최초 게시 시각을 유지한 채 커서 확정만 재시도한다. 이때 확정이 반복해서 실패해도 최근 경보 창은 연장되지 않는다. 파일 교체가 불가능하면 이전 출력이 남으므로 명령 종료 상태와 마지막 성공 시각도 확인한다.

상태 파일을 잃었거나 손상됐을 때는 기존 파일을 보존하고 CLI로 현재 보관 범위를 먼저 수집한다. 이전 커서를 복구할 수 없다면 결측 구간을 별도로 기록하고 새 전용 상태·출력 디렉터리에서 `--init`으로 다시 시작한다. 이전 누계와 단절된다. 재설치를 자동화하거나 한 서비스의 상태를 다른 서비스에 복사하지 않는다.
