# HTTP/2 전단 뒤에서 주문 한도 확인하기

**현행 K에 반영하지 않은 후보 N의 Linux 주문 실습이다.** 저장소 루트에서 [재현 절차](../../bench/results/m37/reproduce.md)에 따라 Python 시험 환경을 준비한다. Rust 1.100.1, Cargo 캐시와 M36 기록 커밋이 있는 Git 저장소에서 다음 한 줄로 후보를 별도 빌드하고 실습한 뒤 정리한다. 운영 중인 바이너리와 저장소 소스는 바뀌지 않는다. [판정](../../bench/M37.md)에서 후보의 제품 반영 여부를 확인한다. 현행 일반판은 이 설정을 읽지 못한다.

```bash
bash examples/m37/run.sh
```

이미 N을 빌드했다면 `KUBIO`를 그 절대 경로로 지정하고 `python3 -B examples/m37/demo.py`를 실행해도 된다. 실습기는 기동 전에 31개 요청의 입력과 기대값을 구성한다. `--dry-run`은 계획만 출력한다. 실습에는 6초 이상의 토큰 보충 대기가 있다. 실습기가 직접 만든 루프백 서비스·일회용 CA와 키·합성 자격은 종료할 때 정리한다. OS 신뢰 저장소와 실제 서비스에는 손대지 않는다.

## 결과 읽기

[설정 틀](orders.toml.in)에서 주소 다섯 개를 루프백 임시 포트로 채워 실행한다. 표의 ‘상대’는 Kubio에 연결한 소켓의 출발지다. ‘판정 주소’는 미리 규정한 입력의 기대값이다. 인증과 업무 수신이 있을 때는 각 수신처에서 XFF 한 개와 그 값을 확인한다. 전달이 없을 때는 요청별 응답과 원점 수신 0건, 구간별 카운터로 확인한다. 원점 A·B와 고객 주소 A·B는 별개다.

|행|확인할 동작|
|---|---|
|`socket_front`|실제 전단이 고객의 XFF를 버리고 수신 소켓의 127.0.0.10을 쓴다. 전단은 127.0.0.2에서 Kubio로 연결한다.|
|`multihop`, `parallel_B`|이후 입력은 같은 전단 연결에 합성 체인을 직접 싣는다. A의 세션 검증을 멈추고 B의 응답을 먼저 완료한다.|
|`mapped`, `A_after_burst`|A를 IPv4 매핑 IPv6로 보내도 같은 토큰을 쓴다. 네 번째는 429이며 인증과 업무 수신이 모두 없다.|
|`B_same_h2`, `admin_denied`, `second_site`|B(192.0.2.11)는 같은 HTTP/2 연결에서 주문한다. C(192.0.2.99)는 허용 대역 안에서도 관리 경로가 거절된다. 다른 사이트의 A는 주문한다.|
|`session_denied`, `session_fault`, `no_refund`|인증기가 403 또는 503을 반환한 주문도 한도를 쓴다. 업무 원점은 받지 않는다.|
|`saturated`, `origin_failure2`, `standby`|고객 4명 뒤 새 주소의 로컬 503과 업무 503을 구분한다. 업무 원점 A의 두 실패만 제외에 기여한다. B가 처리하는 동안 양쪽 능동 점검이 성공한다.|
|`cert_rotated`, `approving`, `same_reload`, `invalid_reload`|새 인증서 연결에도 A의 한도를 유지한다. 승인 대기 중 재로드한 주문은 이전 헤더 규칙으로 끝난다. 동일 설정과 잘못된 후보도 A를 풀어 주지 않는다.|
|`refill`, `next_empty`|6초에 하나씩 보충한다. 한 건 승인 후 다시 429가 된다.|
|`old_proxy`, `new_proxy`, `rollback`|신뢰 목록에서 127.0.0.2를 빼면 기존 연결의 다음 요청부터 403이다. 새 경계에서는 127.0.0.3을 허용한다. 처음 문서를 재적용해 기존 연결의 접근을 복원한다.|

## 설정을 바꿀 때

- 루프백 신뢰 목록과 작은 용량은 격리 실습 전용이다. 운영자는 접속 주소를 받아 XFF를 정제하는 실제 전단부터 확인한다. 전단의 고정 송신 주소만 지정하고 별도 접근 제어로 직접 경로를 닫은 뒤 `require_proxy`를 켠다. 전단을 통제하지 못하면 그 전단의 XFF를 신뢰하지 않는다.
- `/admin`과 하위 경로는 같은 ACL을 적용한다. `/admin2`는 404다. 주문과 관리 경로는 한 사이트 안에서 `orders` 한도를 공유한다. NAT 뒤의 여러 사용자도 주소가 같으면 한도를 공유한다.
- 변경 전 검증된 설정을 별도로 보관한다. 모든 요청이 거절되면 관리 소켓을 유지한 채 기존 문서를 원래 위치에 원자적으로 복원하고 `kubio check -c site.toml`, `kubio reload -c site.toml`, `kubio status -c site.toml` 순으로 확인한다. 허용 전단과 직접 연결을 각각 다시 확인한다. 신뢰 목록 변경 및 원복은 해당 사이트의 새 버킷을 만든다. 이전 잔량을 복원하지 않는다.

N을 별도로 빌드하고 `KUBIO`를 설정한 뒤 원장을 남기려면 새 출력 경로를 사용한다. 마지막 명령은 서버를 기동하지 않고 수신·세대·시한·인증서와 변조 사본을 검산한다.

```bash
out=$(mktemp -d "$KUBIO_WORK/shop.XXXXXXXX")
python3 -B examples/m37/demo.py "$out/shop.json" --dry-run > "$out/shop.plan.json"
python3 -B examples/m37/demo.py "$out/shop.json"
python3 -B -c 'from examples.m37 import replay as r; import sys; print(r.markdown(r.verify(sys.argv[1])))' "$out"
```
