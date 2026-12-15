# Kubio 개발 재개

- 작업을 시작할 때 [원본 개발 지시](docs/Rust_Web_Server_Codex_Prompt.md)를 전부 읽고 [진행 상황](STATUS.md)을 코드, 테스트와 대조한다. 첫 미완료 항목부터 이어간다.
- Linux x86_64, stable Rust, Cargo.lock 기준이다. 임시 작업과 빌드는 디스크 기반 TMPDIR 아래에 둔다. 이 환경에서는 `source scripts/env.sh`로 준비한다.
- 실제 바이너리와 직접 띄운 루프백 백엔드로 검증한다. 공인 CA 주문, 운영 트래픽 전환, 운영 중인 서비스나 OS 신뢰 저장소 변경은 하지 않는다.
- 설정·동작이 바뀌면 설정 참조, 호환성 표, STATUS.md를 함께 갱신한다. 성능은 입력·조건과 원본 결과가 있는 측정에 한해 기록한다.

## 성능 검증과 재개

- [M22 제품 X와 지연](bench/M22.md) · [호환성 원장](docs/m22-matrix.json) · [복원과 검산](bench/results/m22/reproduce.md). `python3 -B bench/m22_verify.py | cmp - bench/results/m22/decision.json`으로 먼저 확인한다. M21 검증기는 임시 복사본에만 M22 제품 패치를 역적용해 B를 복원한 뒤 사용한다. M22 일반판과 진단의 Cargo 출력은 분리한다. 세 서비스 46개 계약을 통과했으나 독립 호스트에서 지연을 검증할 때까지 운영 전환은 보류한다. 이전 측정·원격 검증·L4를 자동 실행하지 않는다. 다음 개발 후보는 M23 설정 이식 도구다. 아래는 당시 재개 기록이다.

- [M21 제품과 회귀 판정](bench/M21.md) · [운영 절차](docs/operations.md) · [복원과 검산](bench/results/m21/reproduce.md). 현재 작업 트리는 M21 B다. 테스트 의존성이 있는 환경에서 `python3 -B bench/m21_verify.py | cmp - bench/results/m21/decision.json`으로 검산한다. M19 검증기는 제품 A를 복원한 임시 복사본에서만 사용한다. 12,000 RPS p99 경보가 미해결이라 운영 전환은 보류한다. 분리 호스트에서 발생기 출발 지연과 제품 지연을 구분하는 것이 우선이다. 기존 부하, PGO 학습이나 L4를 자동 실행하지 않는다. 아래는 이전 기록이다.

- [M20 첫 성능 결산](bench/M20.md) · [오프라인 HTML](bench/M20.html) · [측정 원본과 재현](bench/results/m20/reproduce.md). M19 일반판 K와 선택형 P, Caddy·NGINX OSS·Traefik Proxy의 새 L1~L3를 완료했다. `python3 -B bench/m20_audit.py --check` 후 `python3 -B bench/m20_present.py bench/results/m20/summary.json --output bench --check`로 검산한다. 제품은 M18 X와 M19 배포 방식으로 유지한다. 다음 과제는 운영 안정성·복구·관측성이다. [L4](docs/m20-extended.md)는 별도 요청 전까지 실행하거나 예약하지 않는다. 아래는 이전 단계의 재개 기록이다.

- [M19 선택형 PGO](bench/M19.md)와 [원본](bench/results/m19/)을 확인한다. `source scripts/env.sh` 후 `python3 -B bench/verify_m19.py`로 단기 결과를 검산한다. M20 주 비교는 M18 제품의 일반판 A이며 P는 별도 튜닝 비교다. [배포 방법](docs/release.md)과 [해시](bench/results/m19/m20.json)를 확인하고 학습이나 이전 실험을 자동 재개하지 않는다.

- [M18 통합 채택](bench/M18.md)과 [원본](bench/results/m18/)이 현재 제품의 기준이다. `source scripts/env.sh` 후 `python3 -B bench/m18_verify.py`로 제품과 패치를 대조하고, 이전 M16·M17 기준선은 임시 복사본에서 검산한다. 기존 패치나 진단 의존성을 제품에 다시 적용하지 않는다. 후속 부하는 완료했다. [연기 목록](docs/deferred-validation.md)은 자동 실행하지 않는다.
- [M17 원점 연결과 스트리밍](bench/M17.md) 및 [원본](bench/results/m17/)을 확인한다. 당시 동시성 32에서 처리량이 두 순서 모두 하락해 M16 B를 유지했다. `python3 -B bench/m17_report.py bench/results/m17/follow.json`으로 당시 판정을 검산한다. M17 패치나 진단 중단본, 분리 실험을 자동 재개하지 않는다.
- [M16 통합 채택](bench/M16.md)과 [원본](bench/results/m16/)은 M18의 대조 기준이다. `python3 -B bench/m16_report.py bench/results/m16/follow.json`으로 검산한다. `source scripts/env.sh` 후 `python3 -B bench/m16_verify.py`는 M16 반영 직후 소스와 패치 일치 여부를 검사한다. 제품에 이미 적용한 패치를 재적용하지 않는다. M10 4종 비교는 과거 자료다.
- [M15 성공당 CPU](bench/M15.md)와 [원본](bench/results/m15/)을 먼저 확인한다. `python3 -B bench/m15_report.py bench/results/m15/primary.json`으로 프로파일·기전·회귀·주 실험을 검산한다. 연결별 IP 헤더 값 재사용은 CPU 기준에 미달해 기각했다. 제품은 A를 유지했다. M10~M14 구조 실험, 기각 패치와 미실행 후속 부하를 자동 재개하지 않는다.
- [M14 공유 요청 한도](bench/M14.md)와 [원본](bench/results/m14/)을 먼저 확인한다. `python3 -B bench/m14_report.py bench/results/m14/score.json`으로 제어·원인·성능 검사를 함께 검산한다. 정확성은 통과했지만 성능 기준에 미달해 현행 A를 유지하고 실행 구조 실험을 종료했다. 이전 진단이나 패치를 자동으로 재개하지 않는다.
- [M13 단일 포트 비교](bench/M13.md)와 [원본](bench/results/m13/)을 확인한다. `python3 -B bench/m13_report.py bench/results/m13/follow.json`으로 L1 부분 종료와 보완 계측, 두 L2의 분기를 검산한다. 두 후보 모두 반복 A/A 처리량 기준에 미달했다. 제품은 현행 유지다. 임시 패치와 이전 시험을 자동 재개하지 않는다.
- [M12 독립 런타임 비교](bench/M12.md)와 [원본](bench/results/m12/)을 먼저 대조한다. `python3 -B bench/m12_report.py bench/results/m12/follow.json`으로 L1과 두 L2의 연결을 확인한다. R/S에서 CPU 효율이 개선됐지만 R/A 처리량은 A/A 차이를 넘지 못했다. 제품은 현행을 유지한다. M12 패치는 격리된 임시 소스에만 적용하고 이전 실험을 자동으로 재개하지 않는다.
- [M11 워커 고정·실행 구조 비교](bench/M11.md)와 [원본](bench/results/m11/)을 대조한다. `python3 -B bench/m11_summary.py bench/results/m11/primary.json`과 `structure.json`을 검산한다. 워커 고정은 미채택이다. 제품과 진단 빌드를 분리한다.
- [M10 배치·풀 분리 결과](bench/M10.md)와 [원본](bench/results/m10/)을 확인한다. 프로세스 격리 이득은 풀만 나눴을 때 재현되지 않았다. 제품은 그대로다. `bench/m10_report.py`로 배치·풀·h2 원본을 검증한다. 진단 패치는 임시 소스와 별도 Cargo target에서만 쓴다. 이전 진단을 자동 재개하지 않는다.
- [M9 지시](docs/Kubio_M9_Codex_Prompt.md)와 [진단·복원 기록](bench/M9.md)을 확인한다. 소스와 원본을 보존하고, 미채택 후보는 자동 적용하지 않는다. M9의 A/A와 각 A/B는 `bench/m9_pairs.py`, 이전 L3와의 비교는 `bench/m9_history.py`로 검증한다. 임시 복사본에 계측 패치를 적용할 때 제품과 별도 Cargo target을 쓴다.
- [M8 통합 지시](docs/Kubio_M8_Unified_Prompt.md)가 이전 시간·완료 조건보다 우선한다. [M7](bench/M7.md)과 [M8](bench/M8.md)의 변경 근거, 실행 중인 측정과 원본을 보존한다. [실행 절차](bench/README.md)에 따라 `python3 -B bench/m8.py`로 Kubio, Caddy, NGINX OSS, Traefik Proxy의 공통 프록시를 비교한다. 제품별 기능 시험을 분리하고 성능 변경 전후의 Kubio도 교차 검증한다.
- 먼저 같은 옵션으로 `--dry-run`한다. L1 `smoke`는 30초, 기본 L2 `quick`은 180초(1초 예열, 3~5초씩 2회), 마감 L3 `standard`는 600초(2초 예열, 8~10초씩 3회) 이내다. 한 사이클의 기동·직결·예열·모든 조합·정리를 합친 상한이다. 분할 우회와 측정 중 빌드·다른 부하를 피한다. L3까지 잠정치다.
- 새로운 출력 파일을 지정한다. 중단 후 동일 장비·실행 파일·도구·설정·인증서·원점·프로파일과 남은 시간 예산에서만 같은 명령에 `--resume`을 추가한다. `python3 -B bench/report.py FILE`로 검증한다. 정식 보고서에 네 제품의 실행 상태, 제외 사유, 동일 조건 원본과 재현 명령을 남긴다.
- 정식 비교와 장시간 검증은 [별도 목록](docs/deferred-validation.md)의 L4 `extended`에 속한다. 사용자가 별도로 요청한 경우에만 실행한다. 과거 `--formal`·`--continuous` 결과나 미완료 시료를 자동 재개하지 않는다.
