# M22 · SPA와 다중 호스트 서비스 대조

[시험기](../../../tests/m22_sites.py)는 [계약 원장](../../../tests/m22_sites_cases.py)의 합성 요청을 세 실행 파일에 보낸다. C는 M20과 같은 Caddy, B는 M21 Kubio, X는 M22 Kubio다. 원점 이름 A·B는 실행 파일과 독립적이다. 세 실행 파일은 순서대로 기동하고 각자 격리된 설정 디렉터리와 임시 포트를 쓴다. 관리 포트와 자동 HTTPS를 끈 Caddy는 로컬 HTTP만 사용한다.

- [Caddyfile](Caddyfile.in)과 [TOML](kubio.toml.in)의 `@PORT@`는 각 제품의 수신 포트다. `@A@`와 `@B@`는 시험기가 제어하는 두 루프백 원점의 포트다. 원점은 수신 메서드·경로·쿼리·헤더·본문과 응답 코드를 기록한다. `/health`는 상태 점검만 담당한다.
- `spa.test`의 API와 정적 리소스를 먼저 분기한다. API의 404는 원래 응답을 유지하고 누락된 리소스에만 오류 본문을 제공한다. SPA 대체는 마지막 경로에 한정한다. `/api/*`의 접두어를 제거하고 `/api`는 유지한다. 정적 자원은 조건부 GET의 검증자를 각 서버에서 받아 다시 보낸다. 압축은 인코딩 선택과 Vary를 확인한 뒤 압축을 푼 본문을 검증한다.
- `rules.test`는 헤더·쿼리·메서드가 모두 일치할 때만 쓰기를 원점 B로 전달한다. 같은 요청을 `other.test`로 보내면 원점 A로 전달한다. 위조 전달 헤더를 포함하는 별도 요청에서 실제 접속 정보가 적용되는지 확인한다. `/priority`는 Caddy의 지시어 정렬을, `/explicit`은 명시적 route 순서를 시험한다. Location은 따라가지 않는다.
- `/pool`은 세 상태에서 각 네 건씩 시험한다. 원점 A의 점검 응답을 200 → 503 → 200으로 바꾸고 각 상태에서 두 번 이상 관측한 뒤 요청한다. 실제 서비스 응답은 계속 200이므로 잘못된 제외·복귀는 원점 원장에서 확인한다. 순서 대신 상태별 허용 원점 집합, 요청별 전달 횟수와 응답을 검사한다.
- B에서는 X에 추가한 키를 생략하고 정확한 `/api`를 접두어보다 앞에 두어 기존 TOML로 같은 분기를 표현한다. M21의 경로 대소문자 구별과 308 고정 등 기본값은 변경하지 않는다. 실행별 설정 전체를 원본에 함께 보관한다.
- 필수 필드는 계약 원장과 시험기의 `check_response`에 있다. 응답과 원점 요청의 원래 헤더는 반복 필드를 보존하는 배열로 기록한다. 제품 고유 헤더, 실행별 검증자 등의 취급은 실행 전 계획의 `policy`에 남긴다. 디렉터리·파일 308은 Caddy의 HTML 링크와 Kubio의 빈 본문을 별도로 검증하고 같은 상태와 Location을 요구한다.

저장소 루트에서 사전 계획을 기록한 후 같은 입력으로 실행한다. 시험기는 결과와 계획을 덮어쓰지 않는다. 기존 자료의 검산은 실행 파일이나 서버 없이 가능하다.

```sh
python3 -B tests/m22_sites.py --audit bench/results/m22/sites.json
```

별도 승인된 새 단기 시험에서만 아래를 실행한다. `KUBIO`는 검증할 M22 일반판 절대 경로로 설정한다. Python 3.14 미만이면 zstd 명령이 필요하다.

```sh
source scripts/env.sh
out="$KUBIO_WORK/sites.json"
python3 -B tests/m22_sites.py --before dist/m21/kubio-B --kubio "$KUBIO" --output "$out" --dry-run
python3 -B tests/m22_sites.py --before dist/m21/kubio-B --kubio "$KUBIO" --output "$out"
python3 -B tests/m22_sites.py --audit "$out"
```
