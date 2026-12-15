# 안정성 검증 마일스톤

**사용자의 별도 요청이 있어야 L4를 시작한다.** M8의 개발·마감 검증은 L1~L3만 수행한다. [전체 연기 목록](../docs/deferred-validation.md)에 항목별 실행 시간, 자원, 판정 기준과 마지막 검증 상태를 기록했다. 아래는 2026-12-15에 M7에서 이관한 Kubio·Caddy 2종의 재현 절차다. 이미 확보한 [M7 자료](M7.md)를 유지한다. 아래 항목은 아직 완료하지 않았다.

| 상태 | 항목 | 완료 판단 |
|---|---|---|
| 중단 | M7-H2 · 변경 후 HTTP/2 HTTPS 10,000건/초, 30분 연속 | Kubio 16분과 9,600,000건만 확보했다. [중단 시료](results/m7/https-h2-after-interrupted.json)를 보관했다. Caddy의 변경 후 짝 측정은 시작 전이었다. 새 시험에서 두 서버 각각 같은 연결 풀로 연속 30분을 채우고 분별 성공·누락·지연과 CPU·RSS·FD를 대조한다. 기존 16분을 합치지 않는다. |
| 미실행 | M7-HTTP · 변경 후 전체 HTTP 정식 비교와 경계 재검증 | 고정·정적·프록시 최대 처리량과 도착률 전 구간을 새 바이너리로 재측정한다. M7의 경계 탐색은 기준 바이너리로 완료했다. 변경 후에는 1만 개 유지 + 2만 건/초를 별도로 확인했다. |
| 미실행 | M7-CONN · 전체 단계 장시간 연결 시험 | 512부터 10,000까지 네 유형의 각 단계를 5회 교차한다. M7에서는 전체 단계를 단기로, 10,000을 별도 정식으로 측정했다. |
| 미실행 | REUSE · 같은 서버에서 대량 연결 생성·해제 반복 | 1만 개 해제 후 FD와 재접속이 회복돼도 RSS는 높게 남았다. 같은 PID에서 다회 반복해 휴지기 RSS, 열린 FD, 업스트림 유휴 풀과 다음 부하의 p99가 누적 악화하는지 확인한다. |

## 재개할 때

별도 요청 범위에 맞춰 [M7 개발 환경](M7.md#재현-순서)을 준비하고 아래에서 해당 항목만 실행한다. 이 기존 실행기들은 M8의 `--dry-run`을 제공하지 않으므로 [연기 목록](../docs/deferred-validation.md)의 조합과 예상 시간을 먼저 확인한다. 실행 파일과 입력 해시가 다르면 새 결과로 구분한다. 성능 실험 중 다른 실험이나 빌드를 겹치지 않는다. 공인 CA나 서비스 포트를 사용하지 않는다.

```bash
stable=$(mktemp -d "$KUBIO_WORK/stability.XXXXXXXX")

# M7-H2
python3 -B bench/soak.py --profile extended --continuous --proto h2 --cert-dir "$stable/certs" --output "$stable/h2.json"

# M7-HTTP
python3 -B bench/run.py --profile extended --formal --output "$stable/closed.json"
python3 -B bench/run.py --profile extended --formal --sweep --scheduled-only --cases static proxy \
  --rates 10000 15000 20000 25000 30000 40000 50000 65000 --output "$stable/sweep.json"
python3 -B bench/report.py "$stable/closed.json"
python3 -B bench/report.py "$stable/sweep.json"

# M7-CONN
python3 -B bench/connections.py --profile extended --capacity scaled --formal --output "$stable/held.json"
python3 -B bench/capacity.py "$stable/held.json"
```

목표 기준은 예정 시각부터 검증 완료까지 p99 ≤ 10ms, 오류와 누락 합계 ≤ 0.1%다. 30분 연속 시험은 분별로, 도착률별 정식 시험은 15초 예열 후 60초 측정 5회 모두 충족해야 통과한다. 실행 중 중단했다면 같은 실행 파일·인증서·도구·설정·환경에서 동일한 명령에 `--resume`을 추가한다. M7의 기존 16분은 새 도구로 이어 측정하지 않는다. 연속 시험은 중단된 제품의 전체 30분을 새 풀에서 다시 시작한다. 같은 PID로 부하를 반복하는 검증은 별도 절차 구현이 필요하다.
