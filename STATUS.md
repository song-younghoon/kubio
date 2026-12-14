# 진행 상황 · 2026-12-14

M1~M6 로컬 통합 검증과 HTTP/1.1 처리량 정식 비교를 마쳤다. 다음 과제는 장시간 일정 도착률과 동시 수용량 검증이다. [원본 지시](docs/Rust_Web_Server_Codex_Prompt.md), [설계 결정](docs/design.md), [호환성](docs/compatibility.md), [이전 절차](docs/migration.md)를 함께 확인한다. 프로젝트명은 저장소 이름을 따라 `kubio`로 정했다. 사용자 작업이 없는 빈 저장소에서 시작했다.

## 검증한 범위

Linux x86_64, Rust stable 1.98.0, Python 3.13.14에서 `./scripts/check.sh --pebble` 종료 코드 0을 확인했다. [실행 기록](docs/verification/linux-x86_64.txt)에는 기본 및 경량 빌드의 포맷, Clippy 경고 금지, 단위·프로세스 통합 테스트와 release 빌드 결과가 있다. CI 워크플로는 작성했으며 원격 실행은 하지 않았다.

| 단계 | 실제 실행으로 확인한 항목 |
|---|---|
| M1 | 사례 A·B 파싱, 단일 백엔드, GET·HEAD·POST, 쿼리, keep-alive, 404, 잘못된 설정과 정상 종료. 두 서버 요청 9건 대조 |
| M2 | 다중 사이트와 경계, 조건부·범위 응답 200·206·304·404·416, gzip·zstd 해제, 인증 거절 시 서비스 호출 0건 |
| M3 | 격리 네트워크에서 원본 B 실행, 분산·중단·복귀, POST 1회, SSE 첫 이벤트 0.38ms, 32 MiB 양방향 시험 RSS 9,340→9,816 KiB, WebSocket·취소·회복 |
| M4 | 로컬·수동 TLS와 SNI, h2, gRPC 양방향·트레일러, 인증서 거절. Pebble v2.10.3에서 HTTP-01과 TLS-ALPN-01 각각 주문·재시작·갱신·실패·백오프 |
| M5 | 정상 24회와 오류 24회 재로드 중 일반 요청 710건 성공, 오적용·실패 0건. 표본 FD 16, 작업 7~8, RSS 9,552→9,852 KiB. 기존 응답 완료와 1초 유예 후 장기 연결 종료 |
| M6 | 검증된 h3로 정적·프록시 동시 요청, 다음 스트림 재로드, Alt-Svc, UDP 충돌 시 이전 h2·h1 유지. 경량 빌드에서 http3 설정 거부. TOML 9개와 Caddyfile 5개 문서 예제 파싱 |

이 작업 폴더의 `dist/kubio`에 검증한 release 실행 파일을 복사했다. `sha256sum -c dist/SHA256SUMS`로 확인할 수 있다. 빌드 결과는 Git 관리에서 제외한다. 배포 대상 실행 파일은 기본 9,569,176바이트, HTTP/3 제외 8,281,272바이트다. 기본 SHA-256은 `9f7e5803cc14800d14e4f2f2a35e0cd5f99c22aa3e417e1ae5c36784a9b4a486`이다.

## 측정과 남은 범위

- [비교 절차와 전체 결과 경로](bench/README.md). Caddy 2.11.9의 공식 배포 체크섬과 실행 파일을 대조했다. 초기 경량 빌드, 작은 파일 전후, gzip 전후, 일정 도착률, 연결 수, 느린 수신자, TLS 및 운영 비용 원본은 `bench/results/`에 있다.
- [정식 처리량 시험](bench/results/formal.json)은 직결 1개와 서버별 3종 × 5회, 총 31개 시료를 검증했다. 동일 CPU 2개, 동시 32, HTTP/1.1 keep-alive, 예열 15초·측정 60초다. Kubio / Caddy 성공 RPS 중앙값은 고정 응답 198,626 / 90,582, 1 KiB 정적 78,621 / 39,981, 1 KiB 프록시 84,400 / 36,035다. 서버 비교 158,320,522건에서 전송 오류·타임아웃은 0이었다.
- 일정 도착률·연결·혼합·운영 비용은 빠른 비교다. 장시간 도착률별 안정 처리량과 512개 초과 수용량은 입증하지 않았다. 기본 TLS 새 연결과 gzip CPU에서 불리했다. 큰 파일 전송은 발생기 포화 징후가 있었다.
- 공인 CA 발급과 실서비스 전환은 실행하지 않았다. 기존 운영 환경이나 OS 신뢰 저장소는 변경하지 않았다. HTTP/2의 느린 부분 헤더와 윈도 업데이트가 중단된 응답에 별도 절대 시한을 적용하는 방안, 장시간 연결 메모리, 인증서 만료 알림과 복구 훈련을 배포 전에 확인한다.
- Linux 외 운영체제와 원격 CI는 미검증이다. DNS-01, PHP-FPM, 다중 인스턴스 저장소, 동적 서비스 탐색 등은 미지원이다.

## 재개 명령

저장소 루트에서 [README](README.md)의 테스트 환경과 [Pebble 경로](docs/tls.md#자동-검증)를 준비한다. 로그의 임시 작업 폴더명에 의존하지 않는다.

```bash
./scripts/smoke.sh
source scripts/env.sh
cargo build --release --locked
"$KUBIO" check -c examples/local.toml
python3 bench/report.py bench/results/formal.json
```

[벤치마크 준비](bench/README.md) 후 별도 측정 장비에서 `python3 bench/run.py --formal --sweep --cases static proxy --output "$KUBIO_WORK/sustained.json"`으로 동일 부하 검증을 연장한다. 한 번의 시험 동안 다른 부하를 겹치지 않는다. `--formal`은 조건별 15초 예열과 60초 측정을 서버별로 5번 수행하므로 장시간이 필요하다.
