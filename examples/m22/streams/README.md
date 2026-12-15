# 인증된 스트리밍 서비스 비교

이 디렉터리의 두 템플릿은 폐기용 테스트 전용이다. Basic 사용자와 Argon2id 해시는 공개된 합성 입력이다. 운영 설정으로 복사하지 않는다. Caddy 2.11.9에서는 해시 알고리즘을 명시하고 인증 후 원점에 전달하기 전에 Authorization을 제거한다. Kubio는 Basic 자격 증명을 기본으로 제거하므로 해당 줄을 둘 필요가 없다. 두 설정 모두 전달받은 X-Generation을 서버가 설정한 값으로 덮어쓴다.

[시험기](../../../tests/m22_streams.py)는 두 설정을 세대별로 렌더링하고 원본 JSON의 `runs` 아래에 `configs`와 Caddy 변환 결과를 보존한다. `@ADMIN@`, `@HTTP@`, `@TLS@`, `@WEB@`, `@RPC@`는 로컬 시험 전용 임시 포트다. `@VERSION@`은 v1 또는 v2다. 수명 1일의 테스트 CA와 리프 인증서를 임시 폴더에 발급한다. 클라이언트는 IP 주소로 루프백에 연결하면서 manual.test 이름과 인증서를 검증한다. 시스템 신뢰 설정은 건드리지 않는다.

| 사례 | 판정 |
|---|---|
| `stream-{sse,ws,grpc}-deny` | 잘못된 Basic 인증에 각각 401과 같은 challenge가 오고 본문이 비며 원점 도달이 없다. gRPC는 HTTP/2 헤더를 직접 검사한다. |
| `stream-{sse,ws,grpc}-live` | 세 스트림이 모두 첫 데이터를 받은 뒤에만 병렬 요청 취소와 설정 교체를 시작한다. 구세대의 마지막 메시지는 신세대 종료 후 v1로 전달된다. |
| `stream-{sse,ws,grpc}-cancel` | 한 연결을 취소한 뒤 재로드 전에 해당 원점에서 종료를 관측한다. 다른 스트림은 계속 열린다. |
| `stream-{sse,ws,grpc}-reload` | 별도 TLS 연결에서 원점으로 전달한 v2가 응답에도 나타난다. WebSocket은 마스킹한 양방향 프레임과 정상 종료, gRPC는 실제 h2c 백엔드와 메타데이터 및 트레일러를 검사한다. |

각 제품에서 인증 실패 3건과 원점 요청 9건을 관측한다. Caddy의 업그레이드 연결 종료 지연과 Kubio의 세대 종료 유예는 모두 4초로 설정했다. 유예 기간 내 완료를 검증하며 만료 정책이 같다고 가정하지 않는다. 인증 실패의 빈 본문에서 Kubio가 추가하는 Content-Type, 프레이밍, 요청 ID, 날짜, Via, 서버 정보는 사이트 계약과 구분한다. gRPC 라이브러리가 노출하지 않는 성공 응답의 HTTP 상태 줄과 원점 :authority는 판정하지 않는다. 성공 시 gRPC 상태와 전달 헤더를 검사한다. 첫 데이터 시각에는 TLS와 인증도 포함되며 성능 순위로 해석하지 않는다.

오프라인에서 원본을 검산할 때 아래 명령을 저장소 루트에서 실행한다. 별도 비교가 필요할 때는 [M22 실행 절차](../../../bench/results/m22/reproduce.md)를 따른다.

```bash
python3 -B tests/m22_streams.py --audit bench/results/m22/streams.json
python3 -B tests/m22_stream_audit.py bench/results/m22/streams.json
```
