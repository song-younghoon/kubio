# 사이트별 인증서 위험을 Prometheus에서 확인하기

[전체 실습](../README.md) · [운영 절차](../../../docs/operations.md) · [경보 규칙](alerts.yml) · [규칙 시험](rules.test.yml)

Kubio를 실행하는 소유자 계정으로 [수집기](collect.py)를 실행한다. 수집기는 `kubio metrics`를 호출해 필요한 인증서 수치만 `kubio.prom`에 원자적으로 게시한다. [node_exporter의 textfile 수집기](https://github.com/prometheus/node_exporter#textfile-collector)가 이 파일을 읽는다. Prometheus와 exporter는 각각 루프백에만 바인딩한다. Kubio에 HTTP 관리 포트를 만들거나 개인 키·설정 파일을 모니터링 계정에 제공할 필요가 없다.

## 도구 준비와 오프라인 검사

Linux x86_64, Python 3.13, OpenSSL CLI를 사용했다. [Prometheus 공식 배포본](https://prometheus.io/download/)의 아카이브 해시를 고정했다. 새 셸의 저장소 루트에서 실행한다. 이미 같은 버전의 실행 파일이 있으면 아래 설치 대신 세 실행 파일의 절대 경로를 지정한다.

```bash
set -euo pipefail
unset KUBIO_WORK
source scripts/env.sh
w=$KUBIO_WORK
m=$PWD/examples/m33/monitor
mkdir "$w/prom"
(
  cd "$w/prom"
  a=prometheus-3.13.7.linux-amd64
  b=node_exporter-1.13.1.linux-amd64
  curl -fLsS -O "https://github.com/prometheus/prometheus/releases/download/v3.13.7/$a.tar.gz"
  curl -fLsS -O "https://github.com/prometheus/node_exporter/releases/download/v1.13.1/$b.tar.gz"
  sha256sum -c <<'HASHES'
69b8fa6c5edd912da5f5ad1d8a89520c325cd859a0838b30bf98621e593dac89  prometheus-3.13.7.linux-amd64.tar.gz
5c00c5234f1ee45900b25539a5a0ab82146a098c15c16a4ec3bc855b597a6477  node_exporter-1.13.1.linux-amd64.tar.gz
HASHES
  tar -xzf "$a.tar.gz" --strip-components=1 "$a/prometheus" "$a/promtool"
  tar -xzf "$b.tar.gz" --strip-components=1 "$b/node_exporter"
)
export PROMETHEUS="$w/prom/prometheus" PROMTOOL="$w/prom/promtool" NODE_EXPORTER="$w/prom/node_exporter"
"$PROMTOOL" check config "$m/prometheus.yml"
"$PROMTOOL" check rules "$m/alerts.yml"
"$PROMTOOL" test rules "$m/rules.test.yml"
python3 -B "$m/test_collect.py"
```

[공식 규칙 단위 시험 형식](https://prometheus.io/docs/prometheus/latest/configuration/unit_testing_rules/)을 따른다. 시험에는 가용한 경고·긴급과 제공 불가의 경계, 준비 유예, TLS 비활성, 사이트 번호 재사용, 수집 중단, 짧은 전환과 관측 손실이 포함된다.

## 실제 수집 실습

위 셸에서 실행한다. 이미 빌드한 일반판이 있으면 `KUBIO`를 해당 파일의 절대 경로로 지정한다.

```bash
cargo build --release --locked
trial=(python3 -B "$m/trial.py" --kubio "$KUBIO" --output "$w/monitor.json")
"${trial[@]}" --dry-run
"${trial[@]}"
python3 -B "$m/trial.py" --audit "$w/monitor.json"
```

실습에서 일회용 루트와 1일 리프를 만든다. 만료 이틀 전 긴급 정책으로 같은 사이트 번호에 다른 이름을 배치한 뒤 임계값을 30초로 낮춘다. 유효한 리프는 그대로다. 다시 이틀 전 기준을 3초간 적용해 수집 사이의 위험을 재현한다. 그동안 Prometheus는 이전 파일을 계속 읽는다. 스크레이프·규칙 평가는 실습에서만 250ms 간격이다. 소켓 접근 실패, 오래된 성공 시각, 빈 파일, 수집 복구도 검증한다. 실습에는 Alertmanager나 외부 전송 설정이 없다.

## 서비스에 연결할 때

- `cfg`는 실행 중인 서비스의 설정 경로다. `KUBIO`는 신뢰하는 M33 일반판이다. 전용 디렉터리와 그 상위 경로를 운영자가 관리한다. 한 디렉터리와 한 exporter에는 Kubio 인스턴스를 하나만 연결한다.
- 로컬 실습의 출력 디렉터리는 0700, 결과는 0600이다. 계정을 분리하려면 Kubio 계정이 소유하고 exporter의 읽기 전용 그룹을 상속하는 2750 디렉터리를 준비한다. 이때 파일은 0640으로 게시된다. exporter에는 관리 소켓 권한을 주지 않는다. 쓰기 가능한 공유 디렉터리와 결과 심볼릭 링크는 거절한다.
- 아래는 연결 예시다. 지속 운영은 스케줄러로 수집기를 10초마다 실행한다. 매 호출의 종료 상태를 감시한다. 두 프로세스의 로그도 별도로 확인한다.

```bash
cfg=/path/to/site.toml
dir="$w/textfile"
mkdir -m 700 "$dir"
python3 -B "$m/collect.py" --kubio "$KUBIO" -c "$cfg" --directory "$dir"

# 별도 프로세스로 실행
"$NODE_EXPORTER" --collector.disable-defaults --collector.textfile \
  --collector.textfile.directory="$dir" --web.disable-exporter-metrics \
  --web.listen-address=127.0.0.1:19100

# 별도 프로세스로 실행
"$PROMETHEUS" --config.file="$m/prometheus.yml" --storage.tsdb.path="$w/tsdb" \
  --web.listen-address=127.0.0.1:19090
```

`kubio_collection_success`는 마지막 시도 결과, `kubio_collection_last_success_seconds`는 마지막 성공 Unix 시각이다. 수집은 4초 제한이며 준비되지 않은 서버, 종료 중, 빈 출력, 완료 표식 누락, 소켓 오류를 실패로 처리한다. 실패 파일에서는 이전 성공 시각만 유지하고 현재 사이트 판정을 비운다. 파일 교체 자체가 막히면 이전 파일이 남으므로 시각도 검사한다. 파일을 잃으면 마지막 성공 이력과 슬롯 배정도 잃는다.

| 경보 | 해석과 조치 |
|---|---|
| `KubioRenewalRisk` | 자동 갱신 주의 또는 긴급. 갱신 작업·다음 시도·남은 시간을 확인한다. |
| `KubioManualReplacement` | 운영자가 관리하는 PEM이 주의 또는 긴급 상태다. 원인을 먼저 확인하고 유효한 쌍을 준비한다. |
| `KubioTLSUnavailable` | 준비 유예를 넘긴 미발급, 만료 또는 유효 시작 전 등으로 제공할 수 없다. 새 연결과 해당 이름의 상태를 확인한다. |
| `KubioCollectionMissing` | 수집 실패, 누락, 미래 시각, 마지막 성공 후 30초 초과, exporter 오류 또는 대상 중단이다. 소켓·파일·수집 주기부터 복구한다. 사이트 경보가 사라져도 복구를 추정하지 않는다. |
| `KubioCertificateObservationLoss` | 최근 1분 동안 사건 누락 누계 또는 5초를 넘은 최대 관측 지연이 늘었다. 이벤트 출력 경로와 현재 상태를 직접 확인한다. |

`kubio:current_risk`는 수집이 정상일 때만 보인다. 정상 0, 주의 1, 긴급 2, 제공 불가 3, 발급 준비 4다. 주의와 긴급은 동시에 발화하지 않는다. `site`는 0부터 시작하는 현재 설정 순서다. 수집기는 서버의 불투명한 숫자 식별자를 파일 주석에서만 추적한다. 같은 번호의 관측 대상이 달라지면 유한한 `assignment` 라벨을 0~15에서 순환시킨다. 따라서 갱신한 파일에서 같은 등급이 이어져도 곧바로 다른 경보다. 파일 유실, 두 관측 사이의 교체, 같은 슬롯의 16번 순환까지 영구적으로 구별할 수는 없다. 호스트는 `kubio cert status -c "$cfg" --json`에서 대조한다.

[경보 규칙](https://prometheus.io/docs/prometheus/latest/configuration/alerting_rules/)에 `for`나 해제 지연을 지정하지 않았다. 운영 예시에서 사건 직후 수집·스크레이프·평가를 차례로 놓치면 다음 판정까지 각 10초·10초·5초가 걸릴 수 있다. 여기에 실행 지연과 알림 전달 시간이 추가된다. `for`를 주면 그만큼 더 기다린다. 3초의 긴급 상태는 한 번도 수집되지 않을 수 있다. 로컬 사건과 `kubio_certificate_transitions_total{risk="critical"}` 누계가 확인돼도 외부 알림이 도달했다는 뜻은 아니다. 프로세스 재시작 시 누계도 초기화된다. 새 전체 연결로 호스트와 체인을 검증해야 한다.
