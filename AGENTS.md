# Kubio 개발 재개

- 작업을 시작할 때 [원본 개발 지시](docs/Rust_Web_Server_Codex_Prompt.md)를 전부 읽고 [진행 상황](STATUS.md)을 코드, 테스트와 대조한다. 첫 미완료 항목부터 이어간다.
- Linux x86_64, stable Rust, Cargo.lock 기준이다. 임시 작업과 빌드는 디스크 기반 TMPDIR 아래에 둔다. 이 환경에서는 `source scripts/env.sh`로 준비한다.
- 실제 바이너리와 직접 띄운 루프백 백엔드로 검증한다. 공인 CA 주문, 운영 트래픽 전환, 운영 중인 서비스나 OS 신뢰 저장소 변경은 하지 않는다.
- 설정·동작이 바뀌면 설정 참조, 호환성 표, STATUS.md를 함께 갱신한다. 성능은 입력·조건과 원본 결과가 있는 측정에 한해 기록한다.

## 과업별 Git 운영 규칙

- 사용자가 해당 과업에서 별도로 보류를 지시하지 않는 한, 변경이 있는 과업마다 구현·검증·기록을 마친 뒤 직접 커밋하고 원격 브랜치에 푸시한다. 과업은 사용자가 맡긴 작업 또는 마일스톤 단위로 본다. 독립적인 변경은 커밋을 나누고 과업 종료 시 함께 푸시할 수 있다.
- 시작 시 현재 브랜치와 변경 상태를 확인한다. 해당 과업이 만든 변경만 선별하고 사용자 작업, 비밀 정보, 임시 산출물을 섞지 않는다. 푸시될 커밋 전체도 확인한다. 변경이 없으면 빈 커밋을 만들지 않는다.
- 필요한 테스트와 스테이징된 diff 검토를 마친다. 커밋 제목은 Conventional Commits 형식의 영문 유형과 한국어 요약을 사용한다. 예를 들어 `build: M22.5 Rust 도구 체인과 잠금 파일 갱신`처럼 작성한다. 본문에는 필요한 경우 변경 이유, 검증 결과, 보류 사항을 남긴다.
- 실험이 기각되면 검증된 제품을 유지하고 재현 가능한 실험 패치·검사·판정 기록만 선별해 커밋·푸시한다. 실패한 제품 변경을 채택된 코드로 남기지 않는다.
- 저장소 정책과 기존 추적 관계에 맞는 원격 브랜치로만 일반 푸시한다. upstream이 없고 대상 원격과 동명 작업 브랜치가 명확하면 `git push -u <remote> HEAD:refs/heads/<branch>`로 연결한다. 대상이 불명확하면 임의의 원격이나 기본 브랜치를 고르지 않는다.
- 강제 푸시, 기존 커밋 재작성, 파괴적 초기화, 보호 규칙·검사 우회, 무관한 브랜치나 태그 푸시를 하지 않는다. 충돌이나 권한 문제를 안전하게 해결할 수 없는 경우 원본과 로컬 커밋을 보존한다.
- 푸시 후 `git ls-remote --heads <remote> refs/heads/<branch>`로 실제 원격 SHA를 조회해 로컬 최종 SHA와 대조한다. 원격이 앞서 갔다면 해당 브랜치를 다시 fetch하고 `git merge-base --is-ancestor <local-sha> <fetched-tip>`로 포함 여부를 확인한다. 불일치가 해소되지 않으면 미확인으로 보고한다.
- 최종 답변에는 브랜치, 커밋 SHA와 제목, 푸시 결과, 원격 검증 결과, 남은 변경을 적는다. 푸시 실패·검증 불가와 성공을 구분한다. 커밋·푸시 권한은 배포·병합·릴리스 발행 권한과 별개다.

## 성능 검증과 재개

- [M37 전단 주소와 주문 한도](bench/M37.md) · [검산 환경](bench/results/m37/reproduce.md) · [후보 실습](examples/m37/README.md). 준비한 시험 환경에서 `set -euo pipefail`, `sha256sum --quiet -c bench/results/m37/SHA256SUMS`, `python3 -B bench/m37_verify.py | cmp - bench/results/m37/decision.json` 순으로 확인한다. M36은 `f0a8b3a59d5a13a096a9b9c2ba0ebe22ee5dd9df`의 독립 복사본을 쓴다. 현재 제품은 K다. N은 기능 계약을 통과했으나 기본 경로 F p99가 2/4쌍에서 두 배를 넘어 보류했다. 후보는 별도 복사본에서만 복원한다. M36 B와 섞지 않는다. 다음 우선순위는 승인된 독립 장비의 F·W 검증이다. 운영 전환은 보류하고 추가 지시 없이 이전 부하·외부 부하·L3·L4·PGO·공인 발급·배포를 실행하지 않는다. 아래는 이전 기록이다.

- [M36 메모리와 지연](bench/M36.md) · [재현 환경](bench/results/m36/reproduce.md) · [운영 안내](docs/operations.md#상주-메모리-확인). 시험 환경을 준비해 `set -euo pipefail`, `sha256sum --quiet -c bench/results/m36/SHA256SUMS`, `python3 -B bench/m36_verify.py | cmp - bench/results/m36/decision.json`, `python3 -B bench/m36_present.py --check`로 먼저 검산한다. M35는 `59c9e2f7168e0210aaf2cb3be0132d14ba29216a`의 독립 복사본에서 확인한다. 제품은 K다. B는 다중 HTTP 풀 절감 효과가 있었으나 F의 상대 지연 경보로 보류했다. 실험 패치를 자동 적용하지 않는다. 다음 우선순위는 승인된 독립 호스트의 F·W 검증이다. 운영 전환은 보류하고 이전 부하·외부 부하·L3·L4·PGO·공인 발급·배포는 별도 지시 전 진행하지 않는다. 아래는 이전 기록이다.

- [M35 종합 평가](bench/M35.md) · [사용 사례](bench/M35-features.md) · [재현 환경](bench/results/m35/reproduce.md) · [주문 실습](examples/m35/README.md). 시험 환경을 준비한 뒤 `set -o pipefail`, `sha256sum --quiet -c bench/results/m35/SHA256SUMS`, `python3 -B bench/m35_verify.py | cmp - bench/results/m35/decision.json`, `python3 -B bench/m35_present.py --check`로 시작한다. M34 검산은 `14793b836ff8036c233762d366525988ef97bb4a`의 독립 복사본을 쓴다. [분리 호스트 준비](docs/m35-hosts.md)와 물리 장비 실측을 구분한다. 다음 후보는 별도 승인을 받은 독립 장비의 F·W 검증이다. 운영 전환은 보류하며 새 승인 전에는 이전 단기 부하·외부 부하·L3·L4·PGO·공인 발급·배포를 자동 실행하지 않는다. 아래는 과거 기록이다.

- [M34 최근 인증서 이력](bench/M34.md) · [재현 환경](bench/results/m34/reproduce.md) · [한 명령 실습](examples/m34/README.md). 시험 환경을 준비해 `set -o pipefail`, `sha256sum --quiet -c bench/results/m34/SHA256SUMS`, `python3 -B bench/m34_verify.py | cmp - bench/results/m34/decision.json`으로 시작한다. M33 검산은 `b38f926938f913f8f9e8bdc06c64b85c6d3e1aa6`의 별도 복사본을 사용한다. 현재 상태와 최근 사건, 로그 누락과 전역 이력 공백, 내부 해제와 새 전체 연결을 구분한다. 독립 호스트의 지연·처리량 전환 리허설을 다음 후보로 둔다. 운영 전환은 보류한다. 명시적 요청 전 외부 부하·기존 부하·L3·L4·PGO·공인 발급·배포·외부 통지는 실행하지 않는다. 아래는 이전 기록이다.

- [M33 인증서 경보](bench/M33.md) · [재현 환경](bench/results/m33/reproduce.md). 시험 환경에서 `set -o pipefail`, `sha256sum --quiet -c bench/results/m33/SHA256SUMS`, `python3 -B bench/m33_verify.py | cmp - bench/results/m33/decision.json`으로 시작한다. M32 검산은 `8017e6ad83f390942edabdb153e258e7c7683c9f`의 별도 복사본에서 한다. 등급 해제와 실제 새 연결, 로컬 사건과 외부 수집은 각각 검증한다. 다음 후보는 수집 사이에 끝난 사건을 위한 사이트별 최근 전환 조회다. 독립 호스트 검증 전 운영 전환은 보류한다. 기존 부하·L3·L4·PGO·공인 발급·외부 전송은 자동 재개하지 않는다. 아래는 이전 기록이다.

- [M32 인증서 교체와 자동 복구](bench/M32.md) · [재현 환경](bench/results/m32/reproduce.md). Kubio의 운영 문제를 기준으로 네이티브 TOML과 명령을 설계하고 실제 클라이언트·원점·발급 기관의 관측으로 판정한다. 이식 정확성에 필요한 경우에만 참조판을 대조한다. 이후 과업도 구현·검증·문서화 뒤 위 규칙대로 커밋하고 정상 푸시한다.
- 독립 환경에서 `source scripts/env.sh`와 시험 의존성 준비 후 `set -o pipefail`, `sha256sum --quiet -c bench/results/m32/SHA256SUMS`, `python3 -B bench/m32_verify.py | cmp - bench/results/m32/decision.json`으로 시작한다. M31 검산은 `9fb03b34b50f37a59fa9df6ae655dc1e4da36c2c`의 독립 복사본을 사용한다. 다음 후보는 사이트별 인증서 만료 위험 경보다. 운영 전환은 독립 호스트 검증까지 보류한다. 부하·L3·L4·PGO와 외부 CA 주문은 자동 실행하지 않는다. 아래는 과거 기록이다.

- [M31 주문 실패와 원점 복귀](bench/M31.md) · [재현 환경](bench/results/m31/reproduce.md). 시험 환경 준비 후 `set -o pipefail`, `sha256sum --quiet -c bench/results/m31/SHA256SUMS`, `python3 -B bench/m31_verify.py | cmp - bench/results/m31/decision.json`으로 시작한다. M30은 `205202f60c035a0764fbac1a37a07a33e83e6ae7`의 독립 복사본에서 검산한다. P17은 전용 세션 풀만 이식하며 같은 설정은 실패별 만료 시각을 유지한다. 다음 후보는 인증서 갱신 중 이 상태를 보존하는 자동 HTTPS 이식이다. 독립 호스트 대조 전까지 운영 전환은 보류한다. 부하·L3·L4·PGO는 자동 재개하지 않는다. 아래는 이전 기록이다.

- [M30 인증된 다중 원점](bench/M30.md) · [검산과 복구](bench/results/m30/reproduce.md) · [실습](examples/m30/README.md). 시험 환경을 준비한 뒤 `set -o pipefail`, `sha256sum --quiet -c bench/results/m30/SHA256SUMS`, `python3 -B bench/m30_verify.py | cmp - bench/results/m30/decision.json`으로 먼저 검산한다. M29 검산기는 `6d9c81fcf1dea68d1e39fd4575d2ce693c0c01cc`의 독립 복사본에서만 쓴다. 세션 풀은 `--auth-input session`으로 선택한다. 다음 후보는 P17 수동 장애 창과 상태 코드별 제외다. 주문 POST 재전송은 계속 금지한다. 독립 호스트 검증 전 운영 전환은 보류하고 부하·L3·L4·PGO는 자동 재개하지 않는다. 아래는 과거 기록이다.

- [M29 인증 경로와 재작성](bench/M29.md) · [재현 환경](bench/results/m29/reproduce.md). 독립 시험 환경에서 `set -o pipefail`, `sha256sum --quiet -c bench/results/m29/SHA256SUMS`, `python3 -B bench/m29_verify.py | cmp - bench/results/m29/decision.json`으로 먼저 검산한다. M28 검산은 `6822bfdb8670134be5627f84df077b6b3aad1bf9`의 독립 복사본을 쓴다. 인증 시점 URI와 업무 수신 URI를 분리하며, 단일 사이트의 배타 분기는 `--auth-input session` 선택이 필요하다. 다음 후보는 인증 분기 안에서 여러 업무 원점의 부하 분산·장애 대응 이식이다. 독립 호스트 검증 전 운영 전환을 보류한다. 부하·L3·L4·PGO를 자동 재개하지 않는다. 아래는 과거 기록이다.

- [M28 외부 인증](bench/M28.md) · [검산 환경](bench/results/m28/reproduce.md). 시험 의존성을 준비한 뒤 `set -o pipefail`, `sha256sum --quiet -c bench/results/m28/SHA256SUMS`, `python3 -B bench/m28_verify.py | cmp - bench/results/m28/decision.json`으로 시작한다. `--auth-input session`은 지정 입력과 제거 순서에만 유효하다. 다음 후보는 M29 경로 매칭·재작성·라우팅 우선순위다. 운영 전환은 독립 호스트 검증까지 보류한다. 부하·L3·L4·PGO는 자동 실행하지 않는다. M27 검산기는 `455582fa977da5d92e7d1d367dab71e103352e8a` 독립 복사본에서만 사용한다. 아래는 당시 기록이다.

- [M27 Basic 인증 이식](bench/M27.md) · [재현 환경](bench/results/m27/reproduce.md). `source scripts/env.sh`와 시험 환경 준비 후 `set -o pipefail`, `sha256sum --quiet -c bench/results/m27/SHA256SUMS`, `python3 -B bench/m27_verify.py | cmp - bench/results/m27/decision.json`으로 먼저 검산한다. 복수 계정과 원점 ID는 수동 TLS·고정 프록시에서 검증했다. bcrypt 72바이트 초과 거절과 기존 스트림 유지를 확인한다. 다음 후보는 M22 A03 외부 인증 위임과 검증된 신원 헤더 전달이다. 독립 호스트 검증 전 운영 전환은 보류한다. 기존 부하·L3·L4·PGO는 자동 실행하지 않는다. 이전 M26 검산기는 `160b7f834f735cf373f8e6b9dde88c04b8c0edc6` 독립 복사본에서만 실행한다. 아래는 당시 기록이다.

- [M26 점검 집계와 전환 비교](bench/M26.md) · [재현 환경](bench/results/m26/reproduce.md). `source scripts/env.sh`와 시험 의존성 준비 후 `set -o pipefail`, `sha256sum --quiet -c bench/results/m26/SHA256SUMS`, `python3 -B bench/m26_verify.py | cmp - bench/results/m26/decision.json`으로 먼저 검산한다. 기존 서버는 기본 연속 판정, CLI도 기본 차단을 유지한다. `--probe-counting caddy-2.11.9`는 같은 완료 순서에서의 집계만 선택한다. 중첩 일정과 일반 요청 장애까지 동등하다고 가정하지 않는다. 다음 후보는 M22 A02 bcrypt·다중 사용자 Basic 인증 이식이다. 독립 호스트 검증 전 운영 전환은 보류하고 기존 부하·L3·L4·PGO를 자동 실행하지 않는다. M25 검산기는 `041fd6ba7eeb90146e8e1c421dfabbdcfa103e49` 독립 복사본에서만 실행한다. 아래는 당시 기록이다.

- [M25 점검 정책과 실제 라우팅](bench/M25.md) · [재현 환경](bench/results/m25/reproduce.md). `source scripts/env.sh`와 시험 환경 준비 후 `set -o pipefail`, `sha256sum --quiet -c bench/results/m25/SHA256SUMS`, `python3 -B bench/m25_verify.py | cmp - bench/results/m25/decision.json`으로 먼저 검산한다. 서버는 연속 판정, CLI는 횟수 생략·1만 자동 이식한다. 다음 후보는 Caddy 2.11.9 전환 정책의 명시적 호환 모드와 이식 검증이다. 누적과 중첩 영향을 따로 검증한다. 독립 호스트 검증 전 운영 전환은 보류하고 이전 부하·L3·L4·PGO를 자동 실행하지 않는다. M24 검산기는 `f192ff0d7706dac16e0edde60a46f30a50730bd6`의 별도 복사본에서만 실행한다. 아래는 당시 기록이다.

- [M24 점검 시한](bench/M24.md) · [재현 환경](bench/results/m24/reproduce.md). `source scripts/env.sh`와 시험 환경 준비 후 `set -o pipefail`, `sha256sum --quiet -c bench/results/m24/SHA256SUMS`, `python3 -B bench/m24_verify.py | cmp - bench/results/m24/decision.json`으로 검산한다. 서버 전용 시한과 CLI의 제한된 P16을 채택했다. 원본 34건 자동, 스트림 12건은 리스너 매핑 후 통과했다. 다음 후보는 연속 성공에 따른 복귀 조건이다. 운영 전환은 독립 호스트 검증까지 보류한다. 이전 부하·PGO·L4를 자동 실행하지 않는다. M23 검산기는 `fdafc356d9d4d50de1d50dee23e9946ac16a4e0c`의 별도 복사본에서만 사용한다. 아래는 당시 기록이다.

- [M23 이식 도구](docs/migrate-cli.md) · [판정](bench/M23.md) · [검산 환경](bench/results/m23/reproduce.md). `source scripts/env.sh`와 시험 의존성 준비 후 `set -o pipefail`, `sha256sum --quiet -c bench/results/m23/SHA256SUMS`, `python3 -B bench/m23_verify.py | cmp - bench/results/m23/decision.json`으로 확인한다. M22.5 검산은 `c0d61fb1491a01de53dab57d132568f612535583`의 별도 복사본에서 한다. 일반판 X와 기존 서버 동작은 그대로다. 스트림 12건은 명시한 루프백 리스너로 통과했고 사이트 34건은 P16이 차단했다. 다음 후보는 일반 요청 시한과 독립된 상태 점검 시한이다. P16을 무시하거나 진단 입력을 원본으로 채점하지 않는다. 운영 전환은 독립 호스트 검증까지 보류한다. 이전 실험·PGO·L4를 자동 실행하지 않는다. 아래는 당시 재개 기록이다.

- [M22.5 Rust 갱신](bench/M22_5.md) · [검산과 복원](bench/results/m22_5/reproduce.md). 프로젝트의 Rust 1.100.1과 두 잠금 파일을 사용한다. `python3 -B bench/m22_5_verify.py | cmp - bench/results/m22_5/decision.json`으로 먼저 확인한다. M22 검증은 `301022dea0bb1b722b47b4a8121567cdee8a00d4`의 임시 복사본에서만 실행한다. 일반판은 X다. M19 PGO 프로파일은 재사용하지 않는다. 고정 부하 지연을 독립 호스트에서 확인할 때까지 운영 전환을 보류한다. 이전 부하·PGO 학습·L4를 자동 실행하지 않는다. 다음 과업은 M23 기능 ID 기반 Caddy 설정 이식 도구다. 아래는 이전 재개 기록이다.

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
