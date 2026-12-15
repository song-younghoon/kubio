# M22 · Caddy 사이트 이식 판단표

[참조판 v2.11.9](https://github.com/caddyserver/caddy/releases/tag/v2.11.9)의 [표준 모듈](../bench/results/m22/modules.txt) 136개를 기능 ID에 연결했다. Caddy 실행 파일의 SHA-256은 `a563843e11cbce39c557bd429ebb787d56f49d51d9bbb3292cd9b36b37a60cdf`로 [M20](../bench/results/m20/manifest.json)과 같다.
[사이트 지시어](https://caddyserver.com/docs/caddyfile/directives) 41개와 [요청 매처](https://caddyserver.com/docs/caddyfile/matchers) 17개를 포함한다. 같은 모듈이 여러 처리에 관여하면 대표 ID를 [JSON](m22-matrix.json)에 기록했다. 개별 전역 옵션·플러그인 인자 전체의 문법은 별도로 검토한다.

참조판의 [파서 검사 72건](../bench/results/m22/adapter.json)에서는 위 지시어와 요청 매처, [응답 매처](https://caddyserver.com/docs/caddyfile/response-matchers) 2개와 [원점 선택 정책](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy) 12개를 각각 `caddy adapt`로 변환했다. 참조판이 예시 문법을 모두 수락했다. 이 단계에서는 모듈을 기동하지 않았다. JSON의 `adapter_ids`는 관련 문법의 예시를, `case_ids`는 실제 차등 사례를 가리킨다.

## 판정 읽기

기능 169개를 분류했다. 실제 요청 사례 46개 중 참조판 C는 46개, M21 B는 38개, M22 X는 46개를 통과했다. 한 사례로 여러 기능을 확인하며 일부 사례는 여러 요청과 취소·복구 절차를 포함한다.

| 판정 | B | X |
|---|---:|---:|
| 실측 일치 | 28 | 45 |
| 부분 지원 | 46 | 28 |
| 의도된 차이 | 13 | 14 |
| 미지원 | 70 | 70 |
| 미검증 | 9 | 9 |
| 범위 밖 | 3 | 3 |

- 실측 일치는 명시한 입력과 관찰 항목에 한정된다. 연결된 사례가 하나라도 실패하면 해당 묶음은 부분 지원으로 남긴다. 예를 들어 쓰기 요청에서 원점이 받은 Host만 달라도 같은 요청을 쓴 매처 행이 함께 영향을 받는다. 개별 원인은 원장의 `failures`에서 확인한다.
- 부분 지원은 일부 동작이나 조합만 가능하다. 의도된 차이는 별도 정책 또는 응답 차이를 유지한다. 미지원은 대응 동작이 없다. 미검증은 구현 경로가 있으나 이번에 쌍으로 확인하지 못했다. 범위 밖은 비교 대상에서 제외한다.
- 사례가 없는 행은 코드와 설정 범위의 검토 결과다. P0은 경로·권한·데이터·가용성에 직접 영향을 주는 항목이다. P1은 운영과 기능 검토, P2는 부가 기능 검토가 필요하다. 우선순위와 통과 여부를 분리한다.
- TOML은 선택한 옵션을 설명하는 조각이다. 실행하려면 [사이트](../examples/m22/sites/)와 [스트리밍](../examples/m22/streams/)의 전체 설정을 사용한다. M23에서는 실측 범위 밖의 조건과 모듈을 만나면 자동 변환을 중단하고 원본과 영향을 표시하는 방식을 권장한다.

[사례별 사이트 계약과 원장](../bench/results/m22/sites.json) · [스트리밍 원장](../bench/results/m22/streams.json) · [재현 절차](../bench/results/m22/reproduce.md) · [생성기](../bench/m22_matrix.py)

참조 사이트의 [구성 패턴](https://caddyserver.com/docs/caddyfile/patterns)과 [접두사 제거](https://caddyserver.com/docs/caddyfile/directives/handle_path)는 선언 순서로 풀어서 옮긴다. 기본 정렬과 route의 내부 순서는 다른 사례로 검증한다. 버전별 판정은 고정한 실행 파일의 변환·검증과 요청 기록을 따른다.

[사이트와 구성](#사이트와-구성) | [처리 순서](#처리-순서) | [요청 매처](#요청-매처) | [URI와 메서드](#uri와-메서드) | [요청과 응답](#요청과-응답) | [정적 파일](#정적-파일) | [압축](#압축) | [응답 매처](#응답-매처) | [인증](#인증) | [원점 선택과 복구](#원점-선택과-복구) | [원점 전송과 스트리밍](#원점-전송과-스트리밍) | [수신 TLS와 자동 HTTPS](#수신-tls와-자동-https) | [관측과 운영](#관측과-운영) | [대조 경계](#대조-경계)

## [사이트와 구성](https://caddyserver.com/docs/caddyfile/patterns)

| ID | Caddy와 의미 | Kubio TOML | 차이와 영향 | 근거와 사례 | B → X |
|---|---|---|---|---|---|
| S01 P0 | [`http://spa.test`](https://caddyserver.com/docs/caddyfile/patterns)<br>호스트마다 다른 경로 선택 | `[[site]]`<br>`host="spa.test"`<br>`tls="off"` | 같은 주소에 사이트를 나누고 각 이름을 명시<br>미등록 호스트는 별도 계약 필요 | [config](../src/config.rs) [data](../src/server/data.rs)<br>`spa.root` `rules.host` | 실측 일치 → 실측 일치 |
| S02 P1 | [`*.example.org`](https://caddyserver.com/docs/caddyfile/patterns)<br>한 단계 와일드카드 | `[[site]]`<br>`host="*.example.org"` | 정확한 이름 우선, 중복 거절<br>별도 하위 도메인과 인증서 확인 | [config](../src/config.rs) [tls](../src/tls.rs)<br>대조 없음 | 미검증 → 미검증 |
| S03 P0 | [`:8080`](https://caddyserver.com/docs/caddyfile/patterns)<br>호스트 미지정 기본 사이트 | — | 등록 필수, 모르는 이름은 404<br>대표 사이트 자동 전달 금지 | [config](../src/config.rs) [data](../src/server/data.rs)<br>대조 없음 | 의도된 차이 → 의도된 차이 |
| S04 P1 | [`bind 127.0.0.1`](https://caddyserver.com/docs/caddyfile/directives/bind)<br>소켓 주소 선택 | `[server]`<br>`http_listen="127.0.0.1:8080"` | 사이트별 바인딩 없이 프로세스당 HTTP·HTTPS 각 하나<br>추가 주소는 별도 인스턴스 필요 | [config](../src/config.rs) [server](../src/server.rs)<br>`directive.bind`<br>대조 없음 | 부분 지원 → 부분 지원 |
| S05 P1 | [`listener_wrappers proxy_protocol`](https://caddyserver.com/docs/caddyfile/options)<br>앞단 연결의 주소 전달 | — | 헤더와 소켓 피어를 임의 교체하지 않음<br>전단 설정 검토 | [server](../src/server.rs) [data](../src/server/data.rs)<br>대조 없음 | 미지원 → 미지원 |
| S06 P2 | [`import`](https://caddyserver.com/docs/caddyfile/directives/import)<br>외부 파일 또는 조각 전개 | — | 단일 TOML만 입력<br>공유 내용을 검토 후 명시 | [config](../src/config.rs)<br>`directive.import`<br>대조 없음 | 미지원 → 미지원 |
| S07 P1 | [`invoke`](https://caddyserver.com/docs/caddyfile/directives/invoke)<br>이름 있는 경로 호출 | `[[site.route]]`<br>`upstream="api"` | 이름 있는 원점 풀만 공유<br>인증과 변환은 각 경로에 반복 | [config](../src/config.rs) [route](../src/route.rs)<br>`directive.invoke`<br>대조 없음 | 부분 지원 → 부분 지원 |
| S08 P2 | [`caddy adapt / validate`](https://caddyserver.com/docs/caddyfile/patterns)<br>형식 변환과 사전 점검 | — | kubio check는 TOML과 로컬 파일만 검사<br>리슨·발급·원점은 별도 확인 | [config](../src/config.rs) [main](../src/main.rs)<br>대조 없음 | 의도된 차이 → 의도된 차이 |
| S09 P1 | [`http_port / https_port / default_bind`](https://caddyserver.com/docs/caddyfile/options)<br>기본 포트와 리슨 주소 | `[server]`<br>`http_listen="127.0.0.1:8080"`<br>`https_listen="127.0.0.1:8443"` | 실제 포트와 자동 이동 포트가 연결됨<br>포트 매핑 확인 | [config](../src/config.rs) [data](../src/server/data.rs)<br>대조 없음 | 부분 지원 → 부분 지원 |
| S10 P1 | [`{env.*} / {$NAME} / {http.*}`](https://caddyserver.com/docs/caddyfile/concepts)<br>환경 변수·런타임 치환 | — | TOML 자체에는 동적 치환기 없음<br>값을 사전에 검증하고 민감 정보는 격리 | [config](../src/config.rs) [route](../src/route.rs)<br>대조 없음 | 미지원 → 미지원 |

## [처리 순서](https://caddyserver.com/docs/caddyfile/directives)

| ID | Caddy와 의미 | Kubio TOML | 차이와 영향 | 근거와 사례 | B → X |
|---|---|---|---|---|---|
| R01 P0 | [`redir + respond`](https://caddyserver.com/docs/caddyfile/directives)<br>기본 정렬에서 이동 우선 | `[[site.route]]`<br>`path="/priority"`<br>`redirect="/sorted"` | 정렬 결과를 선언 순서로 직접 고정<br>그대로 복사하면 응답이 달라짐 | [config](../src/config.rs) [route](../src/route.rs)<br>`directive.redir` `directive.respond`<br>`rules.sort` | 실측 일치 → 실측 일치 |
| R02 P0 | [`route`](https://caddyserver.com/docs/caddyfile/directives/route)<br>블록 내부 명시 순서 우선 | `[[site.route]]`<br>`path="/explicit"`<br>`respond={status=200,body="explicit"}` | 먼저 종료하는 동작만 한 경로에 기재<br>뒤의 이동이 앞서면 안 됨 | [config](../src/config.rs) [route](../src/route.rs)<br>`directive.route`<br>`rules.route` | 실측 일치 → 실측 일치 |
| R03 P0 | [`handle`](https://caddyserver.com/docs/caddyfile/directives/handle)<br>서로 배타적인 API·정적·기본 분기 | `[[site.route]]`<br>`path_prefix="/keep"`<br>`descendants_only=true` | 여러 경로 중 첫 일치 하나, 원점 오류 뒤 재선택 없음<br>API 404와 자원 누락을 SPA와 구분 | [route](../src/route.rs)<br>`directive.handle`<br>`spa.keep` `spa.api404` `spa.asset404` `spa.deep` | 부분 지원 → 실측 일치 |
| R04 P0 | [`handle_path /api/*`](https://caddyserver.com/docs/caddyfile/directives/handle_path)<br>하위 경로 일치 후 접두사 제거 | `[[site.route]]`<br>`path_prefix="/api"`<br>`descendants_only=true`<br>`strip_prefix=true` | 정확한 /api는 별도 경로로 유지<br>/apix와 원점의 쿼리 확인 | [route](../src/route.rs)<br>`directive.handle_path`<br>`spa.api` `spa.slash` `spa.strip` `spa.apix` | 실측 일치 → 실측 일치 |
| R05 P0 | [`order / route 중첩`](https://caddyserver.com/docs/caddyfile/options)<br>처리기 순서 조정과 연쇄 실행 | `[[site.route]]` | 고정된 인증→변환→최종 처리→응답 편집<br>일반 체인은 자동 변환 금지 | [route](../src/route.rs) [config](../src/config.rs)<br>대조 없음 | 부분 지원 → 부분 지원 |
| R06 P1 | [`map`](https://caddyserver.com/docs/caddyfile/directives/map)<br>입력값을 새 값에 대응 | — | 값 치환기 없음<br>원점에서 처리 | [route](../src/route.rs)<br>`directive.map`<br>대조 없음 | 미지원 → 미지원 |
| R07 P1 | [`vars`](https://caddyserver.com/docs/caddyfile/directives/vars)<br>요청별 변수 설정 | — | 임의 상태 없음<br>사용처와 함께 이전 필요 | [route](../src/route.rs)<br>`directive.vars`<br>대조 없음 | 미지원 → 미지원 |
| R08 P2 | [`templates`](https://caddyserver.com/docs/caddyfile/directives/templates)<br>응답에 템플릿 실행 | — | 본문 실행기 없음<br>사전 렌더링 필요 | [route](../src/route.rs)<br>`directive.templates`<br>대조 없음 | 미지원 → 미지원 |

## [요청 매처](https://caddyserver.com/docs/caddyfile/matchers)

| ID | Caddy와 의미 | Kubio TOML | 차이와 영향 | 근거와 사례 | B → X |
|---|---|---|---|---|---|
| M01 P0 | [`host`](https://caddyserver.com/docs/caddyfile/matchers)<br>같은 경로를 호스트별로 분기 | `[[site]]`<br>`host="other.test"` | 사이트 단위로 명시<br>각 호스트의 원점 확인 | [config](../src/config.rs) [data](../src/server/data.rs)<br>`matcher.host`<br>`rules.host` `rules.match` | 부분 지원 → 실측 일치 |
| M02 P0 | [`path /api`](https://caddyserver.com/docs/caddyfile/matchers)<br>단일 경로 일치 | `[[site.route]]`<br>`path="/api"` | 쿼리는 경로에서 제외<br>/api/와 구분 | [route](../src/route.rs)<br>`matcher.path`<br>`spa.api` `spa.slash` | 실측 일치 → 실측 일치 |
| M03 P0 | [`path /api/*`](https://caddyserver.com/docs/caddyfile/matchers)<br>슬래시 아래만 선택 | `[[site.route]]`<br>`path_prefix="/api"`<br>`descendants_only=true` | 접두사만 쓰면 /api도 포함<br>동일 접두사 이웃 경로 분리 | [route](../src/route.rs)<br>`matcher.path`<br>`spa.api` `spa.slash` `spa.strip` `spa.apix` | 실측 일치 → 실측 일치 |
| M04 P0 | [`path /api/*`](https://caddyserver.com/docs/caddyfile/matchers)<br>ASCII 대소문자 무관 경로 | `[[site.route]]`<br>`path_prefix="/api"`<br>`path_ascii_case_insensitive=true`<br>`descendants_only=true` | 기본은 구별, 비 ASCII 동등성 미보장<br>인증·대체 경로마다 명시 | [route](../src/route.rs)<br>`matcher.path`<br>`spa.case` | 부분 지원 → 실측 일치 |
| M05 P0 | [`path /a* 또는 /a%2Fb`](https://caddyserver.com/docs/caddyfile/matchers)<br>문자열 패턴과 이스케이프 경로 | — | 세그먼트 경계, 인코딩한 슬래시·점 경로 거절<br>접두사만으로 번역 금지 | [route](../src/route.rs)<br>`matcher.path`<br>대조 없음 | 의도된 차이 → 의도된 차이 |
| M06 P0 | [`method POST`](https://caddyserver.com/docs/caddyfile/matchers)<br>쓰기 메서드로 제한 | `[[site.route]]`<br>`method="POST"` | 토큰 하나, 대소문자 구별<br>다중 메서드는 분리 | [route](../src/route.rs)<br>`matcher.method`<br>`rules.match` `rules.method` | 부분 지원 → 실측 일치 |
| M07 P0 | [`header X-Mode blue`](https://caddyserver.com/docs/caddyfile/matchers)<br>요청 헤더 값 일치 | `[[site.route]]`<br>`headers={X-Mode="blue"}` | 문자열 일치만 허용<br>존재·패턴 조건 변환 금지 | [route](../src/route.rs)<br>`matcher.header`<br>`rules.match` `rules.header` | 부분 지원 → 실측 일치 |
| M08 P0 | [`query lane=fast`](https://caddyserver.com/docs/caddyfile/matchers)<br>쿼리 값 일치 | `[[site.route]]`<br>`query={lane="fast"}` | form 방식으로 디코딩 후 키마다 하나 이상 일치<br>중복·빈 값은 추가 확인 | [route](../src/route.rs)<br>`matcher.query`<br>`rules.match` `rules.query` | 부분 지원 → 실측 일치 |
| M09 P0 | [`@write`](https://caddyserver.com/docs/caddyfile/matchers)<br>이름 붙인 복합 AND 조건 | `[[site.route]]`<br>`path="/submit"`<br>`method="POST"`<br>`headers={X-Mode="blue"}`<br>`query={lane="fast"}` | 같은 표 안에서 전부 만족해야 선택<br>부분 일치로 POST 전달 금지 | [route](../src/route.rs)<br>`rules.match` `rules.method` `rules.header` `rules.query` | 부분 지원 → 실측 일치 |
| M10 P1 | [`not`](https://caddyserver.com/docs/caddyfile/matchers)<br>조건 집합 부정 | — | 일반 부정 연산 없음<br>배타적 분기 재설계 | [route](../src/route.rs)<br>`matcher.not`<br>대조 없음 | 미지원 → 미지원 |
| M11 P0 | [`client_ip`](https://caddyserver.com/docs/caddyfile/matchers)<br>신뢰 체인을 따른 주소 분기 | — | 앞단 신뢰 목록 없음<br>주소 기반 권한 규칙 누락 금지 | [route](../src/route.rs) [proxy](../src/proxy.rs)<br>`matcher.client_ip`<br>대조 없음 | 미지원 → 미지원 |
| M12 P0 | [`remote_ip`](https://caddyserver.com/docs/caddyfile/matchers)<br>직접 연결 주소로 분기 | — | 경로에 IP 조건 없음<br>접근 제어 필요 시 이전 보류 | [route](../src/route.rs)<br>`matcher.remote_ip`<br>대조 없음 | 미지원 → 미지원 |
| M13 P1 | [`expression`](https://caddyserver.com/docs/caddyfile/matchers)<br>CEL 조건식 | — | 표현식 실행 없음<br>복합 정책 수동 검토 | [route](../src/route.rs)<br>`matcher.expression`<br>대조 없음 | 미지원 → 미지원 |
| M14 P1 | [`file`](https://caddyserver.com/docs/caddyfile/matchers)<br>파일 존재에 따른 분기 | `[site.route.files]`<br>`try_files=["/index.html"]` | 최종 파일 처리기 안의 대체만 가능<br>존재 여부에 따른 프록시 불가 | [route](../src/route.rs) [files](../src/files.rs)<br>`matcher.file`<br>대조 없음 | 부분 지원 → 부분 지원 |
| M15 P1 | [`header_regexp`](https://caddyserver.com/docs/caddyfile/matchers)<br>헤더 정규식 | — | 정확한 값만 허용<br>캡처 사용처 확인 | [route](../src/route.rs)<br>`matcher.header_regexp`<br>대조 없음 | 미지원 → 미지원 |
| M16 P1 | [`path_regexp`](https://caddyserver.com/docs/caddyfile/matchers)<br>경로 정규식 | — | 정확한 경로와 접두사만 허용<br>동적 주소는 별도 설계 | [route](../src/route.rs)<br>`matcher.path_regexp`<br>대조 없음 | 미지원 → 미지원 |
| M17 P1 | [`protocol`](https://caddyserver.com/docs/caddyfile/matchers)<br>HTTP 버전·스킴 분기 | — | 경로에서 프로토콜 조건 없음<br>버전별 다른 경로 수동 검토 | [route](../src/route.rs)<br>`matcher.protocol`<br>대조 없음 | 미지원 → 미지원 |
| M18 P0 | [`tls`](https://caddyserver.com/docs/caddyfile/matchers)<br>TLS 요청 속성 분기 | — | 사이트 TLS 정책만 제공<br>인증서 조건 접근 제어 불가 | [route](../src/route.rs) [tls](../src/tls.rs)<br>`matcher.tls`<br>대조 없음 | 미지원 → 미지원 |
| M19 P1 | [`url_pattern`](https://caddyserver.com/docs/caddyfile/matchers)<br>URL 구성 요소 패턴 | — | URLPattern 미지원<br>치환 규칙 누락 금지 | [route](../src/route.rs)<br>`matcher.url_pattern`<br>대조 없음 | 미지원 → 미지원 |
| M20 P2 | [`vars`](https://caddyserver.com/docs/caddyfile/matchers)<br>변수 값 조건 | — | 요청 변수 미지원<br>상태 의존성 검토 | [route](../src/route.rs)<br>`matcher.vars`<br>대조 없음 | 미지원 → 미지원 |
| M21 P2 | [`vars_regexp`](https://caddyserver.com/docs/caddyfile/matchers)<br>변수 정규식 | — | 검색·캡처 없음<br>다른 처리기 필요 | [route](../src/route.rs)<br>`matcher.vars_regexp`<br>대조 없음 | 미지원 → 미지원 |
| M22 P1 | [`*`](https://caddyserver.com/docs/caddyfile/matchers)<br>일치하지 않을 때 기본 분기 | `[[site.route]]` | 무조건 경로는 마지막 한 개만 허용<br>미등록 호스트에는 적용되지 않음 | [config](../src/config.rs) [route](../src/route.rs)<br>`spa.deep` `rules.method` | 실측 일치 → 실측 일치 |

## [URI와 메서드](https://caddyserver.com/docs/caddyfile/directives/uri)

| ID | Caddy와 의미 | Kubio TOML | 차이와 영향 | 근거와 사례 | B → X |
|---|---|---|---|---|---|
| U01 P0 | [`redir /old /new?{query} 307`](https://caddyserver.com/docs/caddyfile/directives/redir)<br>지정 상태와 쿼리 보존 이동 | `[[site.route]]`<br>`redirect="/new"`<br>`redirect_status=307`<br>`preserve_query=true` | Kubio 기본 308, 쿼리 명시 필요<br>클라이언트 재요청의 메서드 보존 확인 | [route](../src/route.rs)<br>`directive.redir`<br>`rules.redirect` | 부분 지원 → 실측 일치 |
| U02 P1 | [`redir … html`](https://caddyserver.com/docs/caddyfile/directives/redir)<br>문서·임의 코드 또는 변수 이동 | `[[site.route]]`<br>`redirect="/new"` | 고정 경로·URL과 301·302·303·307·308<br>동적 목적지 수동 검토 | [route](../src/route.rs)<br>`directive.redir`<br>대조 없음 | 부분 지원 → 부분 지원 |
| U03 P0 | [`rewrite * /target?foo=bar`](https://caddyserver.com/docs/caddyfile/directives/rewrite)<br>원점 경로와 쿼리 일괄 교체 | `[[site.route]]`<br>`rewrite="/target"`<br>`rewrite_query="foo=bar"` | 생략하면 원래 쿼리 유지, 재매칭 없음<br>기존 쿼리 전달 범위 확인 | [route](../src/route.rs)<br>`directive.rewrite`<br>`rules.rewrite` | 부분 지원 → 실측 일치 |
| U04 P0 | [`uri strip_prefix /api`](https://caddyserver.com/docs/caddyfile/directives/uri)<br>접두사 제거와 원래 쿼리 보존 | `[[site.route]]`<br>`path_prefix="/api"`<br>`strip_prefix=true` | 일치 경로 기준으로 세그먼트 제거<br>아래 경로만 원하면 descendants_only 필요 | [route](../src/route.rs)<br>`directive.uri`<br>`spa.slash` `spa.strip` | 실측 일치 → 실측 일치 |
| U05 P1 | [`uri replace / path_regexp / strip_suffix / query`](https://caddyserver.com/docs/caddyfile/directives/uri)<br>부분 치환·쿼리 항목별 조작 | — | 고정 경로·쿼리 교체만 제공<br>동적 변경은 원점으로 이동 | [route](../src/route.rs)<br>`directive.uri`<br>대조 없음 | 미지원 → 미지원 |
| U06 P0 | [`method`](https://caddyserver.com/docs/caddyfile/directives/method)<br>요청 메서드 변경 | — | 같은 이름의 TOML 키는 매칭용<br>쓰기 의미 보존 필요 | [route](../src/route.rs)<br>`directive.method`<br>대조 없음 | 미지원 → 미지원 |

## [요청과 응답](https://caddyserver.com/docs/caddyfile/directives/header)

| ID | Caddy와 의미 | Kubio TOML | 차이와 영향 | 근거와 사례 | B → X |
|---|---|---|---|---|---|
| H01 P0 | [`request_header X-Generation v1`](https://caddyserver.com/docs/caddyfile/directives/request_header)<br>원점 요청에 헤더 지정 | `[[site.route]]`<br>`request_headers={X-Generation="v1"}` | 인증 후 고정 값 편집<br>교체 시점의 세대 구분 | [route](../src/route.rs)<br>`directive.request_header`<br>`stream-sse-reload` `stream-ws-reload` `stream-grpc-reload` | 실측 일치 → 실측 일치 |
| H02 P0 | [`reverse_proxy header_up`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>원점 요청 헤더 교체·삭제 | `[[site.route]]`<br>`request_headers={X-Route="primary"}`<br>`remove_request_headers=["X-Discard"]` | 연결·프레이밍 헤더 편집 제한<br>수신 원장 대조 필요 | [route](../src/route.rs) [proxy](../src/proxy.rs)<br>`directive.reverse_proxy`<br>`rules.match` | 부분 지원 → 실측 일치 |
| H03 P0 | [`reverse_proxy header_down`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>클라이언트 응답 헤더 교체·삭제 | `[[site.route]]`<br>`response_headers={X-Site="public"}`<br>`remove_response_headers=["X-Internal"]` | 고정 값과 필드 단위 삭제<br>내부 헤더 노출 점검 | [route](../src/route.rs)<br>`directive.reverse_proxy`<br>`rules.match` | 부분 지원 → 실측 일치 |
| H04 P0 | [`header +Set-Cookie`](https://caddyserver.com/docs/caddyfile/directives/header)<br>독립 필드 두 줄 추가 | `[[site.route]]`<br>`append_response_headers={Set-Cookie=["a=one","b=two"]}` | 배열 순서 유지, 다른 편집과 이름 중복 금지<br>쿠키를 쉼표로 합치지 않음 | [route](../src/route.rs)<br>`directive.header`<br>`rules.cookies` | 부분 지원 → 실측 일치 |
| H05 P1 | [`header ? / > / replace`](https://caddyserver.com/docs/caddyfile/directives/header)<br>기본값·지연 적용·정규식 교체 | — | 동적·조건부 편집 없음<br>보안 헤더 누락 방지 | [route](../src/route.rs)<br>`directive.header`<br>대조 없음 | 미지원 → 미지원 |
| H06 P1 | [`respond`](https://caddyserver.com/docs/caddyfile/directives/respond)<br>고정 상태와 본문 | `[[site.route]]`<br>`respond={status=200,body="explicit"}` | 최종 동작 하나, 200~599<br>본문 금지 상태 확인 | [route](../src/route.rs)<br>`directive.respond`<br>`rules.route` | 실측 일치 → 실측 일치 |
| H07 P1 | [`abort`](https://caddyserver.com/docs/caddyfile/directives/abort)<br>연결 중단 | — | 임의 중단 설정 없음<br>상태 응답으로 바꾸려면 별도 합의 | [route](../src/route.rs)<br>`directive.abort`<br>대조 없음 | 미지원 → 미지원 |
| H08 P1 | [`error`](https://caddyserver.com/docs/caddyfile/directives/error)<br>오류 처리기로 전달 | `[[site.route]]`<br>`respond={status=404}` | 일반 상태 응답, 오류 경로 재진입 없음<br>오류 컨텍스트 치환 불가 | [route](../src/route.rs)<br>`directive.error`<br>대조 없음 | 부분 지원 → 부분 지원 |
| H09 P0 | [`handle_errors 404`](https://caddyserver.com/docs/caddyfile/directives/handle_errors)<br>자원 누락에만 지정 오류 본문 | `[[site.route]]`<br>`errors={404="missing asset"}` | 파일 경로 전용, 사이트 errors는 원점 응답도 교체 가능<br>API 404 본문과 구분 | [route](../src/route.rs)<br>`directive.handle_errors`<br>`spa.asset404` `spa.api404` | 부분 지원 → 실측 일치 |
| H10 P1 | [`intercept`](https://caddyserver.com/docs/caddyfile/directives/intercept)<br>다른 처리기 응답 가로채기 | — | 후속 경로 실행 없음<br>원점별 오류 흐름 재설계 | [route](../src/route.rs)<br>`directive.intercept`<br>대조 없음 | 미지원 → 미지원 |
| H11 P1 | [`request_body max_size`](https://caddyserver.com/docs/caddyfile/directives/request_body)<br>요청 본문 최대 크기 | `[server.limits]`<br>`body_bytes=268435456` | 서버 전체의 바이트 한도<br>스트리밍 중 초과 시 이미 일부 전송 가능 | [data](../src/server/data.rs) [config](../src/config.rs)<br>`directive.request_body`<br>대조 없음 | 부분 지원 → 부분 지원 |
| H12 P1 | [`request_body set`](https://caddyserver.com/docs/caddyfile/directives/request_body)<br>요청 본문 교체 | — | 프레임 전달만 지원<br>동적 변환은 원점에서 처리 | [route](../src/route.rs)<br>`directive.request_body`<br>대조 없음 | 미지원 → 미지원 |
| H13 P1 | [`timeouts`](https://caddyserver.com/docs/caddyfile/directives/timeouts)<br>경로별 읽기·쓰기·최소 속도 | `[server.limits]`<br>`body_idle_s=60` | 공통 유휴 제한, 최소 속도 없음<br>느린 업로드·SSE 별도 확인 | [data](../src/server/data.rs) [config](../src/config.rs)<br>`directive.timeouts`<br>대조 없음 | 부분 지원 → 부분 지원 |
| H14 P2 | [`push`](https://caddyserver.com/docs/caddyfile/directives/push)<br>HTTP/2 서버 푸시 | — | 푸시 경로 없음<br>별도 자원 로딩 필요 | [server](../src/server.rs)<br>`directive.push`<br>대조 없음 | 미지원 → 미지원 |
| H15 P1 | [`header +Link`](https://caddyserver.com/docs/caddyfile/directives/header)<br>독립 링크 헤더 추가 | `[[site.route]]`<br>`append_response_headers={Link=["</app.css>"]}` | Set-Cookie와 Link만, 이름별 1~32개<br>여러 Link 값은 추가 차등 확인 | [route](../src/route.rs)<br>`directive.header`<br>대조 없음 | 미검증 → 미검증 |
| H16 P1 | [`handle_errors`](https://caddyserver.com/docs/caddyfile/directives/handle_errors)<br>오류 상태별 고정 페이지 | `[[site]]`<br>`errors={502="unavailable"}` | 경로 오류 체인 대신 상태별 본문 치환, 원점 상태에도 적용<br>인증 및 원점 오류 본문의 변경 범위 검토 | [route](../src/route.rs)<br>`directive.handle_errors`<br>대조 없음 | 부분 지원 → 부분 지원 |

## [정적 파일](https://caddyserver.com/docs/caddyfile/directives/file_server)

| ID | Caddy와 의미 | Kubio TOML | 차이와 영향 | 근거와 사례 | B → X |
|---|---|---|---|---|---|
| F01 P1 | [`root * ./public`](https://caddyserver.com/docs/caddyfile/directives/root)<br>문서 루트 설정 | `[site.route.files]`<br>`root="./public"` | TOML 파일 기준, 열린 디렉터리로 제한<br>절대 경로·설정 위치 확인 | [config](../src/config.rs) [files](../src/files.rs)<br>`directive.root`<br>`spa.root` `spa.get` | 실측 일치 → 실측 일치 |
| F02 P0 | [`file_server`](https://caddyserver.com/docs/caddyfile/directives/file_server)<br>GET·HEAD와 본문 길이 | `[site.route.files]`<br>`root="./public"` | 일반 파일, MIME과 길이 대조 범위만<br>미등록 형식·다른 메서드 별도 확인 | [files](../src/files.rs)<br>`directive.file_server`<br>`spa.get` `spa.head` | 실측 일치 → 실측 일치 |
| F03 P1 | [`file_server index`](https://caddyserver.com/docs/caddyfile/directives/file_server)<br>디렉터리 인덱스 제공 | `[site.route.files]`<br>`index="index.html"` | 이름 한 개만 허용<br>다중 후보 순서 재설계 | [files](../src/files.rs)<br>`directive.file_server`<br>`spa.index` | 실측 일치 → 실측 일치 |
| F04 P0 | [`try_files {path} /index.html`](https://caddyserver.com/docs/caddyfile/directives/try_files)<br>SPA의 존재하지 않는 주소 대체 | `[site.route.files]`<br>`try_files=["/index.html"]` | 최대 16개 고정 대체, 프록시로 재매칭 없음<br>API와 자산을 별도 경로에 먼저 둠 | [files](../src/files.rs) [route](../src/route.rs)<br>`directive.try_files`<br>`spa.root` `spa.deep` `spa.apix` `spa.asset404` `spa.api404` | 부분 지원 → 실측 일치 |
| F05 P1 | [`file_server`](https://caddyserver.com/docs/caddyfile/directives/file_server)<br>디렉터리와 파일 끝 슬래시 정규화, 상태와 Location | `[site.route.files]`<br>`canonical_uris=true` | 실제 파일 또는 인덱스에 명시적으로 활성화, rewrite·strip_prefix와 조합 불가. GET 본문은 F06 참조<br>쿼리까지 포함해 목적지 확인 | [files](../src/files.rs)<br>`directive.file_server`<br>`spa.dir` `spa.file` | 부분 지원 → 실측 일치 |
| F06 P2 | [`file_server`](https://caddyserver.com/docs/caddyfile/directives/file_server)<br>GET 정규화 이동 본문 | `[site.route.files]`<br>`canonical_uris=true` | Caddy의 HTML 안내 대신 빈 본문<br>본문 의존 클라이언트 변경 | [files](../src/files.rs)<br>`directive.file_server`<br>`spa.dir` `spa.file` | 부분 지원 → 의도된 차이 |
| F07 P1 | [`file_server`](https://caddyserver.com/docs/caddyfile/directives/file_server)<br>단일 바이트 구간 206 | `[site.route.files]`<br>`root="./public"` | 다중 범위는 무시<br>미디어 다중 범위는 이전 보류 | [files](../src/files.rs)<br>`directive.file_server`<br>`spa.range` | 실측 일치 → 실측 일치 |
| F08 P1 | [`file_server`](https://caddyserver.com/docs/caddyfile/directives/file_server)<br>ETag·수정 시각 재검증 | `[site.route.files]`<br>`root="./public"` | 각 서버가 발행한 검증자 사용, 값 자체 다름<br>전환 시 캐시 재검증 고려 | [files](../src/files.rs)<br>`directive.file_server`<br>`spa.etag` `spa.modified` | 실측 일치 → 실측 일치 |
| F09 P1 | [`file_server`](https://caddyserver.com/docs/caddyfile/directives/file_server)<br>If-Match·If-Range·416 응답 | `[site.route.files]`<br>`root="./public"` | 단일 범위만 지원<br>실제 캐시와 후속 대조 | [files](../src/files.rs)<br>`directive.file_server`<br>대조 없음 | 미검증 → 미검증 |
| F10 P1 | [`file_server browse`](https://caddyserver.com/docs/caddyfile/directives/file_server)<br>디렉터리 나열 | — | 목록 생성 없음<br>인덱스 파일 별도 필요 | [files](../src/files.rs)<br>`directive.file_server`<br>대조 없음 | 미지원 → 미지원 |
| F11 P0 | [`file_server hide`](https://caddyserver.com/docs/caddyfile/directives/file_server)<br>파일별 노출 제한 | — | 임의 숨김 패턴 없음<br>공개 파일만 별도 루트에 배치 | [files](../src/files.rs) [config](../src/config.rs)<br>`directive.file_server`<br>대조 없음 | 미지원 → 미지원 |
| F12 P0 | [`file_server`](https://caddyserver.com/docs/caddyfile/directives/file_server)<br>심볼릭 링크 접근 | `[site.route.files]`<br>`root="./public"` | 루트 내부 심볼릭 링크도 거절<br>링크 기반 배포 변경 | [files](../src/files.rs)<br>`directive.file_server`<br>대조 없음 | 의도된 차이 → 의도된 차이 |
| F13 P2 | [`fs`](https://caddyserver.com/docs/caddyfile/directives/fs)<br>가상 파일 시스템 선택 | — | 로컬 디렉터리만 허용<br>원격 저장소 직접 연결 불가 | [files](../src/files.rs)<br>`directive.fs`<br>대조 없음 | 미지원 → 미지원 |
| F14 P1 | [`file_server pass_thru`](https://caddyserver.com/docs/caddyfile/directives/file_server)<br>파일 누락 시 후속 처리 | — | 최종 파일 동작이며 후속 처리기 없음<br>대체 순서 수동 구현 | [files](../src/files.rs) [route](../src/route.rs)<br>`directive.file_server`<br>대조 없음 | 미지원 → 미지원 |
| F15 P1 | [`try_files {path} {path}.html`](https://caddyserver.com/docs/caddyfile/directives/try_files)<br>변수 후보와 존재 파일 선택 정책 | — | 고정 대체 파일만 순서대로 확인<br>확장자 생략 규칙 검토 | [files](../src/files.rs)<br>`directive.try_files`<br>대조 없음 | 미지원 → 미지원 |

## [압축](https://caddyserver.com/docs/caddyfile/directives/encode)

| ID | Caddy와 의미 | Kubio TOML | 차이와 영향 | 근거와 사례 | B → X |
|---|---|---|---|---|---|
| E01 P1 | [`encode gzip`](https://caddyserver.com/docs/caddyfile/directives/encode)<br>gzip 협상·Vary·복원 본문 | `[[site]]`<br>`compress=true` | 두 코덱 함께 활성화, 임계값과 MIME 정책 고정<br>작은 파일·무압축도 점검 | [encode](../src/files/encode.rs)<br>`directive.encode`<br>`spa.gzip` | 실측 일치 → 실측 일치 |
| E02 P1 | [`encode zstd`](https://caddyserver.com/docs/caddyfile/directives/encode)<br>zstd 협상·Vary·복원 본문 | `[[site]]`<br>`compress=true` | 두 코덱 함께 활성화, 동률 zstd 우선<br>캐시 키 재검토 | [encode](../src/files/encode.rs)<br>`directive.encode`<br>`spa.zstd` | 실측 일치 → 실측 일치 |
| E03 P1 | [`file_server precompressed gzip zstd`](https://caddyserver.com/docs/caddyfile/directives/file_server)<br>사전 압축 파일 사용 | `[[site]]`<br>`compress=true` | 오래된 파일 제외, 별도 우선순위 없음<br>같은 본문을 배포 단계에서 확인 | [files](../src/files.rs)<br>`directive.file_server`<br>대조 없음 | 미검증 → 미검증 |
| E04 P2 | [`file_server precompressed br`](https://caddyserver.com/docs/caddyfile/directives/file_server)<br>Brotli 파일 선택 | — | br 없음<br>정적 자산 재생성 | [encode](../src/files/encode.rs)<br>`directive.file_server`<br>대조 없음 | 미지원 → 미지원 |
| E05 P1 | [`encode minimum_length / match`](https://caddyserver.com/docs/caddyfile/directives/encode)<br>코덱 수준·응답 필터 | `[[site]]`<br>`compress=true` | 최소 크기와 MIME 목록 고정, SSE 제외<br>비밀과 사용자 입력을 함께 압축하지 않도록 확인 | [encode](../src/files/encode.rs)<br>`directive.encode`<br>대조 없음 | 부분 지원 → 부분 지원 |

## [응답 매처](https://caddyserver.com/docs/caddyfile/response-matchers)

| ID | Caddy와 의미 | Kubio TOML | 차이와 영향 | 근거와 사례 | B → X |
|---|---|---|---|---|---|
| V01 P1 | [`status 404 / 5xx`](https://caddyserver.com/docs/caddyfile/response-matchers)<br>응답 코드·상태군 분기 | `[[site]]`<br>`errors={404="missing"}` | 정확한 오류 상태별 본문만 가능, 임의 처리기 선택 불가<br>프록시 상태군 대체 규칙 분리 | [route](../src/route.rs)<br>`response.status`<br>대조 없음 | 부분 지원 → 부분 지원 |
| V02 P1 | [`header Content-Type text/*`](https://caddyserver.com/docs/caddyfile/response-matchers)<br>응답 헤더 패턴 분기 | — | 임의 조건부 응답 매처 없음<br>헤더별 변환 검토 | [route](../src/route.rs)<br>`response.header`<br>대조 없음 | 미지원 → 미지원 |

## [인증](https://caddyserver.com/docs/caddyfile/directives/basic_auth)

| ID | Caddy와 의미 | Kubio TOML | 차이와 영향 | 근거와 사례 | B → X |
|---|---|---|---|---|---|
| A01 P0 | [`basic_auth argon2id kubio`](https://caddyserver.com/docs/caddyfile/directives/basic_auth)<br>단일 사용자 거절·승인과 서비스 원점 격리 | `[[site.route]]`<br>`basic_auth={user="reader",hash="<PHC>"}` | 한 계정, 해시 비용 제한, Kubio가 자격 헤더 제거<br>TLS와 모든 보호 경로에 인증 명시 | [route](../src/route.rs)<br>`directive.basic_auth`<br>`stream-sse-deny` `stream-ws-deny` `stream-grpc-deny` `stream-sse-live` `stream-ws-live` `stream-grpc-live` | 실측 일치 → 실측 일치 |
| A02 P0 | [`basic_auth bcrypt`](https://caddyserver.com/docs/caddyfile/directives/basic_auth)<br>bcrypt·복수 사용자·사용자명 치환 | — | Argon2id 단일 계정만 허용<br>계정 이전 또는 인증 위임 필요 | [route](../src/route.rs)<br>`directive.basic_auth`<br>대조 없음 | 미지원 → 미지원 |
| A03 P0 | [`forward_auth`](https://caddyserver.com/docs/caddyfile/directives/forward_auth)<br>외부 인증 GET과 거절 전달 | `[[site.route]]`<br>`forward_auth="http://127.0.0.1:9000/auth"` | 성공 시 응답 헤더 복사 없음<br>신원 헤더 의존 서비스는 이전 보류 | [route](../src/route.rs) [proxy](../src/proxy.rs)<br>`directive.forward_auth`<br>대조 없음 | 부분 지원 → 부분 지원 |

## [원점 선택과 복구](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)

| ID | Caddy와 의미 | Kubio TOML | 차이와 영향 | 근거와 사례 | B → X |
|---|---|---|---|---|---|
| P01 P0 | [`reverse_proxy 127.0.0.1:9000`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>정적 HTTP 원점으로 요청·본문 전달 | `[[site.route]]`<br>`proxy="http://127.0.0.1:9000"` | 일반 HTTP 경로, 메서드·쿼리와 서비스 본문 검증<br>Host 전달 정책 별도 지정 | [route](../src/route.rs) [proxy](../src/proxy.rs)<br>`directive.reverse_proxy`<br>`rules.match` `spa.keep` `rules.forward` | 부분 지원 → 실측 일치 |
| P02 P0 | [`reverse_proxy header_up Host {upstream_hostport}`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>원점 주소를 Host로 설정 | `[[site.route]]`<br>`upstream="api"` | Kubio 기본, Caddy는 평문에서 명시<br>원래 호스트는 X-Forwarded-Host | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy`<br>`spa.keep` `rules.forward` | 실측 일치 → 실측 일치 |
| P03 P0 | [`reverse_proxy`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>평문 HTTP에서 수신 Host 유지 | `[[site.route]]`<br>`preserve_host=true` | HTTP 전용 옵션, TLS와 h2c에 확대 금지<br>가상 호스트 선택이 달라질 수 있음 | [route](../src/route.rs) [proxy](../src/proxy.rs)<br>`directive.reverse_proxy`<br>`rules.match` | 부분 지원 → 실측 일치 |
| P04 P0 | [`reverse_proxy`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>X-Forwarded-For·Proto·Host 재구성 | `[[site.route]]`<br>`upstream="api"` | 실제 피어·호스트·스킴 기준, 추가 주소 헤더 삭제<br>신뢰 전단이 있으면 P05 확인 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy`<br>`rules.forward` | 실측 일치 → 실측 일치 |
| P05 P0 | [`trusted_proxies / client_ip_headers`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>신뢰 전단 설정 | — | 전단 IP 범위와 원래 주소 신뢰 기능 없음<br>주소별 접근 제어 재검토 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 미지원 → 미지원 |
| P06 P0 | [`lb_policy round_robin`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>활성 원점 집합에 분산 | `[upstream.api]`<br>`balance="round_robin"` | Kubio 기본, Caddy에서 명시, 같은 원점 순서를 계약하지 않음<br>세션 고정 불가 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy` `lb_policy.round_robin`<br>`pool.healthy` | 실측 일치 → 실측 일치 |
| P07 P1 | [`lb_policy least_conn`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>가장 덜 바쁜 원점 선택 | `[upstream.api]`<br>`balance="least_conn"` | 진행 중 요청 수와 순환 동률 처리<br>다중 스트림 배분 재검증 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy` `lb_policy.least_conn`<br>대조 없음 | 부분 지원 → 부분 지원 |
| P08 P1 | [`lb_policy random`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>무작위 원점 선택 | — | Caddy 기본과 다른 순환 기본값<br>같은 분산 방식이 필요하면 이전 보류 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy` `lb_policy.random`<br>대조 없음 | 미지원 → 미지원 |
| P09 P1 | [`lb_policy random_choose`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>무작위 후보 중 부하 비교 | — | 표본 선택 없음<br>큰 풀의 분산 특성 다름 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy` `lb_policy.random_choose`<br>대조 없음 | 미지원 → 미지원 |
| P10 P1 | [`lb_policy weighted_round_robin`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>가중 분산 | — | 중복 대상도 거절<br>이질적 용량 비율 보장 불가 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy` `lb_policy.weighted_round_robin`<br>대조 없음 | 미지원 → 미지원 |
| P11 P1 | [`lb_policy first`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>우선순위 기반 장애 전환 | — | 고정 주 원점 없음<br>대기 원점으로도 요청 갈 수 있음 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy` `lb_policy.first`<br>대조 없음 | 미지원 → 미지원 |
| P12 P0 | [`lb_policy ip_hash / client_ip_hash`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>접속자별 원점 고정 | — | 주소 해시 없음<br>세션 공유 필요 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy` `lb_policy.client_ip_hash` `lb_policy.ip_hash`<br>대조 없음 | 미지원 → 미지원 |
| P13 P0 | [`lb_policy uri_hash / query / header`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>요청값 기반 원점 고정 | — | 해시와 후속 정책 없음<br>샤딩 규칙 별도 구현 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy` `lb_policy.header` `lb_policy.query` `lb_policy.uri_hash`<br>대조 없음 | 미지원 → 미지원 |
| P14 P0 | [`lb_policy cookie`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>쿠키 세션 고정 | — | 쿠키 생성·검증 없음<br>상태 저장형 세션 이전 보류 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy` `lb_policy.cookie`<br>대조 없음 | 미지원 → 미지원 |
| P15 P0 | [`health_uri /health`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>GET 실패 시 제외, 성공 후 재편입 | `[upstream.api]`<br>`health_path="/health"`<br>`health_interval_ms=50` | 2xx 헤더 기준, 제외·복구 집합만 비교<br>복구 시간은 별도 확인 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy`<br>`pool.healthy` `pool.exclude` `pool.recover` | 실측 일치 → 실측 일치 |
| P16 P1 | [`health_headers / health_body / health_status / health_passes / health_fails / health_method / health_timeout / health_request_body / health_port / health_upstream / health_follow_redirects`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>검사 본문·상태·횟수·방법·주소 변경 | — | 요청 본문·다른 주소·연속 임계값·리다이렉트 추적 없음<br>기존 점검과 다른 편입 가능 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 미지원 → 미지원 |
| P17 P0 | [`fail_duration / max_fails / unhealthy_status / unhealthy_latency`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>수동 장애 감지 | `[upstream.api]`<br>`fail_timeout_ms=5000` | 연결 오류·일부 시한·5xx 제외, 능동 검사 시 성공 검사로만 복귀<br>기존 장애율·지연 임계값 재설계 | [proxy](../src/proxy.rs) [observe](../src/proxy/observe.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 부분 지원 → 부분 지원 |
| P18 P0 | [`unhealthy_request_count`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>동시 요청 과부하 제외 | `[upstream.api]`<br>`max_in_flight=128`<br>`max_queue=0`<br>`queue_timeout_ms=250` | 대상별 허가와 풀별 유한 대기열<br>스트림과 터널도 허가 점유 | [proxy](../src/proxy.rs) [lifetime](../src/lifetime.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 부분 지원 → 부분 지원 |
| P19 P0 | [`lb_retries / lb_try_duration / lb_retry_match / lb_try_interval`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>재선택·재전송 조건 | `[upstream.api]`<br>`retries=0`<br>`retry_budget_ms=5000` | 기본 0, 본문 없는 GET·HEAD·OPTIONS만 제한적 허용<br>비멱등 쓰기 재시도 금지 | [proxy](../src/proxy.rs) [transport](../src/proxy/transport.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 의도된 차이 → 의도된 차이 |
| P20 P1 | [`dynamic a / srv / multi`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>DNS 기반 대상 목록 갱신 | — | 고정 원점 주소만 설정<br>서비스 탐색 별도 필요 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 미지원 → 미지원 |
| P21 P1 | [`reverse_proxy unix//… / placeholders`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>Unix 소켓·변수 원점 | — | 운영자가 지정한 HTTP·HTTPS·h2c만 사용<br>목적지 열거 필요 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 미지원 → 미지원 |
| P22 P1 | [`handle_response / replace_status / copy_response / copy_response_headers`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>상태·헤더 매칭 후 응답 재처리 | — | 오류 본문·고정 헤더 이외 응답 체인 없음<br>인증·오류 처리 흐름 재검토 | [route](../src/route.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 미지원 → 미지원 |
| P23 P1 | [`php_fastcgi`](https://caddyserver.com/docs/caddyfile/directives/php_fastcgi)<br>PHP-FPM과 FastCGI 전송 | — | HTTP 외 원점 미지원<br>기존 게이트웨이 유지 | [transport](../src/proxy/transport.rs)<br>`directive.php_fastcgi`<br>대조 없음 | 미지원 → 미지원 |
| P24 P1 | [`reverse_proxy method / rewrite`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>프록시 복제 요청만 변경 | `[[site.route]]`<br>`rewrite="/target"` | 원래 메서드 유지, 경로 선택 후 최종 처리 전 변환<br>인증과 원점에 도달한 요청을 구분 | [route](../src/route.rs) [proxy](../src/proxy.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 의도된 차이 → 의도된 차이 |

## [원점 전송과 스트리밍](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)

| ID | Caddy와 의미 | Kubio TOML | 차이와 영향 | 근거와 사례 | B → X |
|---|---|---|---|---|---|
| T01 P0 | [`transport http tls`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>원점 HTTPS와 이름·체인 검증 | `[upstream.api]`<br>`targets=["https://origin.test"]`<br>`ca_file="ca.pem"` | CA 파일 지정 시 해당 루트만 사용, HTTPS Host는 대상<br>실제 원점과 사설 CA 검증 필요 | [transport](../src/proxy/transport.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 미검증 → 미검증 |
| T02 P0 | [`tls_insecure_skip_verify`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>원점 인증서 검증 해제 | — | 검증 해제 금지<br>유효한 인증서·이름 필요 | [transport](../src/proxy/transport.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 의도된 차이 → 의도된 차이 |
| T03 P0 | [`tls_client_auth / tls_server_name`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>원점 mTLS·서버 이름 재지정 | — | 원점 클라이언트 인증서·별도 SNI 없음<br>mTLS 요구 서비스 이전 불가 | [transport](../src/proxy/transport.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 미지원 → 미지원 |
| T04 P1 | [`tls_trust_pool / tls_curves / tls_renegotiation / tls_except_ports`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>신뢰 원본과 TLS 상세 정책 | `[upstream.api]`<br>`ca_file="ca.pem"` | PEM 파일, 고정 암호 정책과 주소별 스킴<br>기존 PKI 연동 확인 | [transport](../src/proxy/transport.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 부분 지원 → 부분 지원 |
| T05 P1 | [`keepalive / keepalive_idle_conns_per_host`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>유휴 연결 재사용 | `[upstream.api]`<br>`max_idle=16`<br>`idle_timeout_ms=60000` | 전송별 풀, 유휴·본문·터널 시한 공유<br>동시 요청 한도와 별도 조정 | [transport](../src/proxy/transport.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 부분 지원 → 부분 지원 |
| T06 P1 | [`dial_timeout / response_header_timeout / read_timeout / write_timeout`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>원점 시한 | `[upstream.api]`<br>`connect_timeout_ms=3000`<br>`header_timeout_ms=30000` | 연결과 업로드도 헤더 예산에 포함, 별도 쓰기 시한 없음<br>느린 업로드와 SSE 점검 | [proxy](../src/proxy.rs) [transport](../src/proxy/transport.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 부분 지원 → 부분 지원 |
| T07 P1 | [`proxy_protocol / network_proxy / resolvers / dial_fallback_delay`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>별도 TCP·DNS·출구 정책 | — | 기본 연결기 사용<br>사설 DNS·중계망 확인 | [transport](../src/proxy/transport.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 미지원 → 미지원 |
| T08 P1 | [`request_buffers / response_buffers / read_buffer / write_buffer / max_response_header`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>프록시 버퍼 크기 조정 | — | 고정 상한과 프레임 전송, 임의 본문 버퍼링 없음<br>대형 헤더·지연 수신 검증 | [transport](../src/proxy/transport.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 의도된 차이 → 의도된 차이 |
| T09 P0 | [`reverse_proxy SSE`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>첫 이벤트·추가 전송·취소 | `[[site.route]]`<br>`proxy="http://127.0.0.1:9000"` | 이벤트 스트림 압축 제외, 고정 flush 설정 없음<br>유휴 시한과 재접속 확인 | [transport](../src/proxy/transport.rs) [encode](../src/files/encode.rs)<br>`directive.reverse_proxy`<br>`stream-sse-live` `stream-sse-cancel` | 실측 일치 → 실측 일치 |
| T10 P0 | [`reverse_proxy WebSocket`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>HTTP/1.1 업그레이드·양방향·취소 | `[[site.route]]`<br>`proxy="http://127.0.0.1:9000"` | 확장 CONNECT 미지원<br>업그레이드 경로 명시 | [transport](../src/proxy/transport.rs)<br>`directive.reverse_proxy`<br>`stream-ws-live` `stream-ws-cancel` | 실측 일치 → 실측 일치 |
| T11 P0 | [`reverse_proxy h2c://127.0.0.1:9000`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>gRPC 양방향·트레일러·취소 | `[[site.route]]`<br>`proxy="h2c://127.0.0.1:9000"` | 평문 HTTP/2 원점은 명시 필요<br>하위 프로토콜을 확인 | [transport](../src/proxy/transport.rs) [data](../src/server/data.rs)<br>`directive.reverse_proxy`<br>`stream-grpc-live` `stream-grpc-cancel` | 실측 일치 → 실측 일치 |
| T12 P1 | [`stream_timeout / stream_close_delay / flush_interval`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>스트림 종료·갱신 유예·버퍼 플러시 | `[server.limits]`<br>`grace_s=4` | 세대 공통 유예, 개별 절대 시한·플러시 조정 없음<br>장기 연결 재접속 필요 | [data](../src/server/data.rs) [lifetime](../src/lifetime.rs) [transport](../src/proxy/transport.rs)<br>`directive.reverse_proxy`<br>`stream-ws-reload` | 부분 지원 → 부분 지원 |
| T13 P1 | [`transport http versions 3`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>원점 HTTP/3 | — | 클라이언트 수신 측에서만 지원<br>원점 H1·H2 필요 | [transport](../src/proxy/transport.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 미지원 → 미지원 |
| T14 P2 | [`proxy_status_name`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>특정 증분 전달 거절 응답에 프록시 표시 | — | Proxy-Status 생성 옵션 없음<br>진단 헤더 의존성 확인 | [proxy](../src/proxy.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 미지원 → 미지원 |
| T15 P1 | [`transport http compression`](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)<br>원점 압축 협상 | `[[site]]`<br>`compress=true` | 응답 코딩은 사이트 단위, 전송기 압축 옵션 없음<br>이중 압축 및 Vary 확인 | [encode](../src/files/encode.rs) [transport](../src/proxy/transport.rs)<br>`directive.reverse_proxy`<br>대조 없음 | 부분 지원 → 부분 지원 |

## [수신 TLS와 자동 HTTPS](https://caddyserver.com/docs/automatic-https)

| ID | Caddy와 의미 | Kubio TOML | 차이와 영향 | 근거와 사례 | B → X |
|---|---|---|---|---|---|
| L01 P0 | [`tls leaf.pem leaf.key`](https://caddyserver.com/docs/caddyfile/directives/tls)<br>수동 체인으로 테스트 호스트에 TLS 수신 | `[[site]]`<br>`tls={cert="leaf.pem",key="leaf.key"}` | SNI와 SAN 확인, 승인된 테스트 CA로 검증<br>키 파일 보호와 갱신 절차 필요 | [tls](../src/tls.rs) [config](../src/config.rs)<br>`directive.tls`<br>`stream-sse-live` `stream-grpc-live` | 실측 일치 → 실측 일치 |
| L02 P0 | [`strict_sni_host / default_sni / fallback_sni`](https://caddyserver.com/docs/caddyfile/options)<br>요청 Host와 SNI 정책 | — | 누락된 SNI·미등록 이름 거절, 불일치 421<br>도메인 프론팅과 IP 직접 TLS 불가 | [tls](../src/tls.rs) [data](../src/server/data.rs)<br>대조 없음 | 의도된 차이 → 의도된 차이 |
| L03 P1 | [`tls internal`](https://caddyserver.com/docs/caddyfile/directives/tls)<br>로컬 CA로 HTTPS | `[[site]]`<br>`tls="local"` | 시스템 신뢰 저장소 자동 등록 없음<br>격리된 루트를 클라이언트에 지정 | [tls](../src/tls.rs) [storage](../src/tls/storage.rs)<br>`directive.tls`<br>대조 없음 | 미검증 → 미검증 |
| L04 P0 | [`auto_https`](https://caddyserver.com/docs/automatic-https)<br>HTTP에서 HTTPS로 이동 | `[[site]]`<br>`tls="auto"` | 정확한 http_exceptions 경로만 평문 허용<br>평문 예외와 포트 확인 | [data](../src/server/data.rs) [tls](../src/tls.rs)<br>대조 없음 | 미검증 → 미검증 |
| L05 P0 | [`tls issuer acme`](https://caddyserver.com/docs/caddyfile/directives/tls)<br>인증서 자동 발급·갱신 | `[server.acme]`<br>`challenge="http-01"` | HTTP-01 또는 TLS-ALPN-01, 공개 발급과 갱신 미실행<br>격리 CA 결과만으로 전환 금지 | [acme](../src/tls/acme.rs) [storage](../src/tls/storage.rs)<br>`directive.tls`<br>대조 없음 | 미검증 → 미검증 |
| L06 P0 | [`tls issuer zerossl / eab / preferred_chains`](https://caddyserver.com/docs/caddyfile/directives/tls)<br>발급 기관 대체·계정 연동·체인 선택 | — | 공개 발급 기관 자동 전환 없음<br>장애·계약 정책 재설계 | [acme](../src/tls/acme.rs)<br>`directive.tls`<br>대조 없음 | 미지원 → 미지원 |
| L07 P0 | [`tls on_demand / get_certificate`](https://caddyserver.com/docs/caddyfile/directives/tls)<br>요청 시 발급 또는 외부 인증서 선택 | — | 구성에 명시된 이름만 가능<br>동적 테넌트 이전 보류 | [tls](../src/tls.rs)<br>`directive.tls`<br>대조 없음 | 미지원 → 미지원 |
| L08 P0 | [`tls client_auth`](https://caddyserver.com/docs/caddyfile/directives/tls)<br>클라이언트 인증서 요구와 검증 | — | 방문자 mTLS 지원 없음<br>인증 규칙 대체 전 이전 금지 | [tls](../src/tls.rs)<br>`directive.tls`<br>대조 없음 | 미지원 → 미지원 |
| L09 P1 | [`tls load / certs`](https://caddyserver.com/docs/caddyfile/directives/tls)<br>인증서 출처 선택 | `[[site]]`<br>`tls={cert="leaf.pem",key="leaf.key"}` | 디렉터리·인라인·확장 저장소 로더 없음<br>인증서를 개별 명시 | [tls](../src/tls.rs) [storage](../src/tls/storage.rs)<br>`directive.tls`<br>대조 없음 | 부분 지원 → 부분 지원 |
| L10 P1 | [`storage file_system / pki`](https://caddyserver.com/docs/automatic-https)<br>인증서와 계정 영속화 | — | 설정 폴더 아래 .kubio 전용, 다중 인스턴스 공유 금지<br>발급 주체를 하나로 제한 | [storage](../src/tls/storage.rs)<br>대조 없음 | 의도된 차이 → 의도된 차이 |
| L11 P1 | [`tls protocols / ciphers / curves / alpn / match`](https://caddyserver.com/docs/caddyfile/directives/tls)<br>TLS 협상 세부 정책과 접속 조건 | — | rustls 고정 정책, 사용자 지정 핸드셰이크 매처 없음<br>레거시·필수 암호 정책 확인 | [tls](../src/tls.rs)<br>`directive.tls`<br>대조 없음 | 미지원 → 미지원 |
| L12 P1 | [`ech / session_tickets / ocsp_stapling`](https://caddyserver.com/docs/caddyfile/options)<br>ECH 게시·티켓 키·OCSP 세부 운영 | — | 해당 설정 인터페이스 없음<br>인증서 부가 정책 재검토 | [tls](../src/tls.rs)<br>대조 없음 | 미지원 → 미지원 |
| L13 P0 | [`servers protocols h1 h2`](https://caddyserver.com/docs/caddyfile/options)<br>TLS에서 HTTP/1.1·2 수신 | `[server]`<br>`https_listen="127.0.0.1:8443"` | 수신 ALPN 고정, H2 원점 선택은 별도<br>실제 프로토콜별 스트림 확인 | [server](../src/server.rs) [tls](../src/tls.rs)<br>`stream-sse-live` `stream-grpc-live` | 실측 일치 → 실측 일치 |
| L14 P1 | [`servers protocols h3`](https://caddyserver.com/docs/caddyfile/options)<br>HTTP/3·Alt-Svc | `[server]`<br>`http3=true` | 기본 빌드에서 명시 활성화, 별도 UDP 필요<br>UDP 차단 환경과 대체 경로 검증 | [quic](../src/quic.rs) [server](../src/server.rs)<br>대조 없음 | 미검증 → 미검증 |
| L15 P1 | [`servers protocols h2c`](https://caddyserver.com/docs/caddyfile/options)<br>평문 HTTP/2 수신 | — | h2c는 원점 주소에만 허용<br>수신은 TLS 필요 | [server](../src/server.rs)<br>대조 없음 | 미지원 → 미지원 |
| L16 P1 | [`listener_wrappers http_redirect`](https://caddyserver.com/docs/caddyfile/options)<br>TLS 포트로 온 평문 이동 | — | 별도 HTTP 리스너에서만 자동 이동<br>혼용 포트 점검 | [server](../src/server.rs)<br>대조 없음 | 미지원 → 미지원 |
| L17 P0 | [`auto_https off / disable_redirects / disable_certs`](https://caddyserver.com/docs/caddyfile/options)<br>자동 HTTPS 기능을 개별 제어 | `[[site]]`<br>`tls="off"` | 사이트 TLS 전체를 끄거나 수동 인증서와 http_exceptions로 제한<br>보호된 경로의 평문 노출 방지 | [tls](../src/tls.rs) [data](../src/server/data.rs)<br>대조 없음 | 부분 지원 → 부분 지원 |
| L18 P1 | [`tls_automate_names / key_type / renewal_window_ratio / renew_interval / cert_lifetime`](https://caddyserver.com/docs/caddyfile/options)<br>인증서 대상·키·갱신 정책 조정 | — | 구성된 사이트와 내장 갱신 정책만 사용<br>내부 PKI 요구사항 확인 | [tls](../src/tls.rs) [acme](../src/tls/acme.rs)<br>대조 없음 | 미지원 → 미지원 |
| L19 P1 | [`local_certs / skip_install_trust / pki`](https://caddyserver.com/docs/caddyfile/options)<br>로컬 CA와 신뢰 관리 | `[[site]]`<br>`tls="local"` | 로컬 루트 직접 관리, 중간 CA 구성·OS 자동 등록 없음<br>테스트 루트와 개인키 분리 | [tls](../src/tls.rs) [storage](../src/tls/storage.rs)<br>대조 없음 | 부분 지원 → 부분 지원 |
| L20 P1 | [`acme_ca / acme_ca_root / tls_resolvers / email`](https://caddyserver.com/docs/caddyfile/options)<br>ACME 원본과 계정 운영 | `[server.acme]`<br>`directory="https://127.0.0.1:14000/dir"`<br>`ca_cert="root.pem"` | 격리 시험용 루프백과 CA 파일만, 임의 URL·계정 옵션 없음<br>사내 CA와 별도 검증 필요 | [acme](../src/tls/acme.rs)<br>대조 없음 | 부분 지원 → 부분 지원 |

## [관측과 운영](https://caddyserver.com/docs/caddyfile/options)

| ID | Caddy와 의미 | Kubio TOML | 차이와 영향 | 근거와 사례 | B → X |
|---|---|---|---|---|---|
| O01 P1 | [`log`](https://caddyserver.com/docs/caddyfile/directives/log)<br>접근 기록 | `[server]`<br>`access_log=true` | 전역 선택형 JSON, 비밀과 원문 URL 제외<br>기존 수집기 스키마 변경 | [data](../src/server/data.rs) [observe](../src/server/observe.rs)<br>`directive.log`<br>대조 없음 | 부분 지원 → 부분 지원 |
| O02 P1 | [`log_append`](https://caddyserver.com/docs/caddyfile/directives/log_append)<br>로그에 필드 추가 | — | 고정 필드로 제한<br>임의 식별자 의존성 검토 | [data](../src/server/data.rs)<br>`directive.log_append`<br>대조 없음 | 미지원 → 미지원 |
| O03 P1 | [`log_skip`](https://caddyserver.com/docs/caddyfile/directives/log_skip)<br>선택적 기록 생략 | — | 요청별 예외 없음<br>발생량과 버퍼 점검 | [data](../src/server/data.rs)<br>`directive.log_skip`<br>대조 없음 | 미지원 → 미지원 |
| O04 P1 | [`log_name`](https://caddyserver.com/docs/caddyfile/directives/log_name)<br>조건별 로거 분리 | — | 고정 표준 오류 출력<br>서비스별 수집기 필터 필요 | [data](../src/server/data.rs)<br>`directive.log_name`<br>대조 없음 | 미지원 → 미지원 |
| O05 P2 | [`log_level`](https://caddyserver.com/docs/caddyfile/directives/log_level)<br>요청별 로그 수준 지정 | — | 요청 로그 수준 재정의 불가<br>경보 필터 재작성 | [data](../src/server/data.rs)<br>`directive.log_level`<br>대조 없음 | 미지원 → 미지원 |
| O06 P1 | [`log output / format / filter`](https://caddyserver.com/docs/caddyfile/directives/log)<br>매체·순환·인코딩·필드 필터 | — | JSON과 고정 보호 정책, 내장 회전 없음<br>보관·회전은 외부 처리 | [data](../src/server/data.rs) [server](../src/server.rs)<br>`directive.log`<br>대조 없음 | 미지원 → 미지원 |
| O07 P1 | [`metrics`](https://caddyserver.com/docs/caddyfile/directives/metrics)<br>Prometheus 지표 노출 | — | Unix 소켓의 kubio metrics, 공개 핸들러 없음<br>보호된 로컬 수집기 필요 | [observe](../src/server/observe.rs) [admin](../src/server/admin.rs)<br>`directive.metrics`<br>대조 없음 | 의도된 차이 → 의도된 차이 |
| O08 P2 | [`tracing`](https://caddyserver.com/docs/caddyfile/directives/tracing)<br>분산 추적 전송 | — | 요청 번호와 로컬 통계만 제공<br>외부 추적 필수 사이트 검토 | [data](../src/server/data.rs)<br>`directive.tracing`<br>대조 없음 | 미지원 → 미지원 |
| O09 P2 | [`events`](https://caddyserver.com/docs/caddyfile/options)<br>사건 구독과 자동화 실행 | — | 운영 로그만 발행<br>외부 감시기 필요 | [observe](../src/server/observe.rs) [observe](../src/proxy/observe.rs)<br>대조 없음 | 미지원 → 미지원 |
| O10 P0 | [`caddy reload`](https://caddyserver.com/docs/api)<br>이전 스트림 보존과 새 요청 전환 | `[server.limits]`<br>`grace_s=4` | 같은 포트·유예 안에서 확인, CLI와 관리 주소 다름<br>활성 연결 도중의 인증 철회는 별도 검토 | [admin](../src/server/admin.rs) [server](../src/server.rs) [lifetime](../src/lifetime.rs)<br>`stream-sse-reload` `stream-ws-reload` `stream-grpc-reload` | 실측 일치 → 실측 일치 |
| O11 P0 | [`admin / config / persist_config`](https://caddyserver.com/docs/api)<br>관리 API와 설정 저장 | — | 로컬 Unix 소켓 CLI, 원격 JSON 부분 수정·자동 저장 없음<br>배포 전 원본 TOML과 복원본 관리 | [admin](../src/server/admin.rs) [main](../src/main.rs)<br>대조 없음 | 의도된 차이 → 의도된 차이 |
| O12 P1 | [`config load / import`](https://caddyserver.com/docs/caddyfile/options)<br>원격 구성 가져오기 | — | 로컬 파일만 읽음<br>설정 전달 절차 변경 | [config](../src/config.rs) [main](../src/main.rs)<br>대조 없음 | 미지원 → 미지원 |
| O13 P0 | [`grace_period / shutdown_delay`](https://caddyserver.com/docs/caddyfile/options)<br>종료 유예와 준비 상태 | `[server.limits]`<br>`grace_s=30` | 세대별 유예와 종료 공통, 별도 지연 없음<br>배포 종료 기한과 조정 | [lifetime](../src/lifetime.rs) [server](../src/server.rs)<br>대조 없음 | 부분 지원 → 부분 지원 |
| O14 P1 | [`servers max_header_size / timeouts`](https://caddyserver.com/docs/caddyfile/options)<br>수신 연결·헤더·스트림 제한 | `[server.limits]`<br>`header_bytes=32768`<br>`header_timeout_s=10`<br>`streams=100` | 프로세스 공통, 한도 변경 시 재시작<br>HTTP 버전별 한도 확인 | [config](../src/config.rs) [server](../src/server.rs)<br>대조 없음 | 부분 지원 → 부분 지원 |
| O15 P2 | [`debug / servers name / trace`](https://caddyserver.com/docs/caddyfile/options)<br>디버그·리스너 이름 | — | 서버별 이름·관리 프로파일 설정 없음, 주소는 S04<br>기존 관리 도구 점검 | [main](../src/main.rs) [config](../src/config.rs)<br>대조 없음 | 미지원 → 미지원 |
| O16 P1 | [`log_credentials`](https://caddyserver.com/docs/caddyfile/options)<br>접근 기록에 자격 정보 포함 | — | 토큰·쿠키·비밀 쿼리 비기록<br>로그 수집 요구사항 별도 확인 | [data](../src/server/data.rs)<br>대조 없음 | 의도된 차이 → 의도된 차이 |
| O17 P1 | [`servers keepalive_interval / keepalive_idle / keepalive_count / 0rtt`](https://caddyserver.com/docs/caddyfile/options)<br>연결 유지·재개 조정 | — | TCP·QUIC 옵션 별도 조정 없음<br>재전송 안전성과 유휴 자원 검토 | [server](../src/server.rs) [quic](../src/quic.rs)<br>대조 없음 | 미지원 → 미지원 |
| O18 P1 | [`servers expected_dot_headers / expected_underscore_headers`](https://caddyserver.com/docs/caddyfile/options)<br>구분자 있는 요청 필드 정책 | — | 허용 목록 인터페이스 없음<br>원점이 해석하는 헤더 확인 | [data](../src/server/data.rs) [proxy](../src/proxy.rs)<br>대조 없음 | 미지원 → 미지원 |
| O19 P1 | [`servers enable_full_duplex`](https://caddyserver.com/docs/caddyfile/options)<br>요청과 응답의 양방향 전송 제어 | — | 프레임 전송은 제공, 전역 전환 옵션 없음<br>HTTP/1.1 조기 응답 별도 검증 | [data](../src/server/data.rs) [transport](../src/proxy/transport.rs)<br>대조 없음 | 미지원 → 미지원 |
| O20 P2 | [`metrics per_host / otlp`](https://caddyserver.com/docs/caddyfile/options)<br>호스트별 통계·전송 | — | 제한된 레이블의 계수와 로컬 수집만 제공<br>계측 기반 경보 재설계 | [observe](../src/server/observe.rs)<br>`directive.metrics`<br>대조 없음 | 미지원 → 미지원 |

## [대조 경계](https://caddyserver.com/docs/modules/)

| ID | Caddy와 의미 | Kubio TOML | 차이와 영향 | 근거와 사례 | B → X |
|---|---|---|---|---|---|
| Z01 P2 | [`acme_server`](https://caddyserver.com/docs/caddyfile/directives/acme_server)<br>별도 ACME 서비스 제공 | — | 인증서 발급 클라이언트만 범위에 포함<br>기존 CA 서비스 유지 | [acme](../src/tls/acme.rs)<br>`directive.acme_server`<br>대조 없음 | 범위 밖 → 범위 밖 |
| Z02 P0 | [`tls dns <provider>`](https://caddyserver.com/docs/caddyfile/directives/tls)<br>DNS 공급자와 와일드카드 자동 발급 | — | 이 참조판에 공급자 모듈 없음, Kubio DNS-01 미지원<br>수동 인증서 또는 기존 발급기 유지 | [acme](../src/tls/acme.rs)<br>`directive.tls`<br>대조 없음 | 범위 밖 → 범위 밖 |
| Z03 P2 | [`외부 Caddy 모듈·별도 프로토콜 서버`](https://caddyserver.com/docs/modules/)<br>비표준 모듈과 독립 서버 실행 | — | 동적 플러그인과 별도 프로토콜은 대상 외<br>참조판 모듈 목록부터 고정 | [main](../src/main.rs)<br>대조 없음 | 범위 밖 → 범위 밖 |
