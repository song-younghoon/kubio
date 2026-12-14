# Kubio 개발 재개

- 작업을 시작할 때 [원본 개발 지시](docs/Rust_Web_Server_Codex_Prompt.md)를 전부 읽고 [진행 상황](STATUS.md)을 코드, 테스트와 대조한다. 첫 미완료 항목부터 이어간다.
- Linux x86_64, stable Rust, Cargo.lock 기준이다. 임시 작업과 빌드는 디스크 기반 TMPDIR 아래에 둔다. 이 환경에서는 `source scripts/env.sh`로 준비한다.
- 실제 바이너리와 직접 띄운 루프백 백엔드로 검증한다. 공인 CA 주문, 운영 트래픽 전환, 운영 중인 서비스나 OS 신뢰 저장소 변경은 하지 않는다.
- 설정·동작이 바뀌면 설정 참조, 호환성 표, STATUS.md를 함께 갱신한다. 성능은 입력·조건과 원본 결과가 있는 측정에 한해 기록한다.
