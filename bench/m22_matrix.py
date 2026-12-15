"""Generate an offline Caddy → Kubio adoption matrix from the M22 contracts.

Map configuration intent, never executable input. Contract IDs come from
tests/m22_{sites,streams}.py. Run their independent raw audits first.
"""

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
import tomllib
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "bench/results/m22"
DOCS = ROOT / "docs"
CADDY_SHA = "a563843e11cbce39c557bd429ebb787d56f49d51d9bbb3292cd9b36b37a60cdf"
BASE = "https://caddyserver.com/docs/"
DIRECTIVES = frozenset(
    [
        "abort",
        "acme_server",
        "basic_auth",
        "bind",
        "encode",
        "error",
        "file_server",
        "forward_auth",
        "fs",
        "handle",
        "handle_errors",
        "handle_path",
        "header",
        "import",
        "intercept",
        "invoke",
        "log",
        "log_append",
        "log_skip",
        "log_name",
        "log_level",
        "map",
        "method",
        "metrics",
        "php_fastcgi",
        "push",
        "redir",
        "request_body",
        "request_header",
        "respond",
        "reverse_proxy",
        "rewrite",
        "root",
        "route",
        "templates",
        "timeouts",
        "tls",
        "tracing",
        "try_files",
        "uri",
        "vars",
    ]
)
SECTIONS = {
    "S": ("사이트와 구성", "caddyfile/patterns"),
    "R": ("처리 순서", "caddyfile/directives"),
    "M": ("요청 매처", "caddyfile/matchers"),
    "U": ("URI와 메서드", "caddyfile/directives/uri"),
    "H": ("요청과 응답", "caddyfile/directives/header"),
    "F": ("정적 파일", "caddyfile/directives/file_server"),
    "E": ("압축", "caddyfile/directives/encode"),
    "V": ("응답 매처", "caddyfile/response-matchers"),
    "A": ("인증", "caddyfile/directives/basic_auth"),
    "P": ("원점 선택과 복구", "caddyfile/directives/reverse_proxy"),
    "T": ("원점 전송과 스트리밍", "caddyfile/directives/reverse_proxy"),
    "L": ("수신 TLS와 자동 HTTPS", "automatic-https"),
    "O": ("관측과 운영", "caddyfile/options"),
    "Z": ("대조 경계", "modules/"),
}
STATES = {
    "=": "실측 일치",
    "~": "부분 지원",
    "!": "의도된 차이",
    "-": "미지원",
    "?": "미검증",
    "*": "범위 밖",
}
# ID, priority/status, Caddy fragment, meaning, TOML fragment (section/assignments),
# difference, migration impact, source modules, live contracts. "=" needs proof
# from both products. "P" in TOML fragments denotes [upstream.api].
CATALOG = """
S01|0=|http://spa.test|호스트마다 다른 경로 선택|site/host="spa.test";tls="off"|같은 주소에 사이트를 나누고 각 이름을 명시|미등록 호스트는 별도 계약 필요|config server/data|spa.root rules.host
S02|1?|*.example.org|한 단계 와일드카드|site/host="*.example.org"|정확한 이름 우선, 중복 거절|별도 하위 도메인과 인증서 확인|config tls|
S03|0!|:8080|호스트 미지정 기본 사이트|—|등록 필수, 모르는 이름은 404|대표 사이트 자동 전달 금지|config server/data|
S04|1~|bind 127.0.0.1|소켓 주소 선택|server/http_listen="127.0.0.1:8080"|사이트별 바인딩 없이 프로세스당 HTTP·HTTPS 각 하나|추가 주소는 별도 인스턴스 필요|config server|
S05|1-|listener_wrappers proxy_protocol|앞단 연결의 주소 전달|—|헤더와 소켓 피어를 임의 교체하지 않음|전단 설정 검토|server server/data|
S06|2-|import|외부 파일 또는 조각 전개|—|단일 TOML만 입력|공유 내용을 검토 후 명시|config|
S07|1~|invoke|이름 있는 경로 호출|route/upstream="api"|이름 있는 원점 풀만 공유|인증과 변환은 각 경로에 반복|config route|
S08|2!|caddy adapt / validate|형식 변환과 사전 점검|—|kubio check는 TOML과 로컬 파일만 검사|리슨·발급·원점은 별도 확인|config main|
S09|1~|http_port / https_port / default_bind|기본 포트와 리슨 주소|server/http_listen="127.0.0.1:8080";https_listen="127.0.0.1:8443"|실제 포트와 자동 이동 포트가 연결됨|포트 매핑 확인|config server/data|
S10|1-|{env.*} / {$NAME} / {http.*}|환경 변수·런타임 치환|—|TOML 자체에는 동적 치환기 없음|값을 사전에 검증하고 민감 정보는 격리|config route|
R01|0=|redir + respond|기본 정렬에서 이동 우선|route/path="/priority";redirect="/sorted"|정렬 결과를 선언 순서로 직접 고정|그대로 복사하면 응답이 달라짐|config route|rules.sort
R02|0=|route|블록 내부 명시 순서 우선|route/path="/explicit";respond={status=200,body="explicit"}|먼저 종료하는 동작만 한 경로에 기재|뒤의 이동이 앞서면 안 됨|config route|rules.route
R03|0=|handle|서로 배타적인 API·정적·기본 분기|route/path_prefix="/keep";descendants_only=true|여러 경로 중 첫 일치 하나, 원점 오류 뒤 재선택 없음|API 404와 자원 누락을 SPA와 구분|route|spa.keep spa.api404 spa.asset404 spa.deep
R04|0=|handle_path /api/*|하위 경로 일치 후 접두사 제거|route/path_prefix="/api";descendants_only=true;strip_prefix=true|정확한 /api는 별도 경로로 유지|/apix와 원점의 쿼리 확인|route|spa.api spa.slash spa.strip spa.apix
R05|0~|order / route 중첩|처리기 순서 조정과 연쇄 실행|route/[[site.route]]|고정된 인증→변환→최종 처리→응답 편집|일반 체인은 자동 변환 금지|route config|
R06|1-|map|입력값을 새 값에 대응|—|값 치환기 없음|원점에서 처리|route|
R07|1-|vars|요청별 변수 설정|—|임의 상태 없음|사용처와 함께 이전 필요|route|
R08|2-|templates|응답에 템플릿 실행|—|본문 실행기 없음|사전 렌더링 필요|route|
M01|0=|host|같은 경로를 호스트별로 분기|site/host="other.test"|사이트 단위로 명시|각 호스트의 원점 확인|config server/data|rules.host rules.match
M02|0=|path /api|단일 경로 일치|route/path="/api"|쿼리는 경로에서 제외|/api/와 구분|route|spa.api spa.slash
M03|0=|path /api/*|슬래시 아래만 선택|route/path_prefix="/api";descendants_only=true|접두사만 쓰면 /api도 포함|동일 접두사 이웃 경로 분리|route|spa.api spa.slash spa.strip spa.apix
M04|0=|path /api/*|ASCII 대소문자 무관 경로|route/path_prefix="/api";path_ascii_case_insensitive=true;descendants_only=true|기본은 구별, 비 ASCII 동등성 미보장|인증·대체 경로마다 명시|route|spa.case
M05|0!|path /a* 또는 /a%2Fb|문자열 패턴과 이스케이프 경로|—|세그먼트 경계, 인코딩한 슬래시·점 경로 거절|접두사만으로 번역 금지|route|
M06|0=|method POST|쓰기 메서드로 제한|route/method="POST"|토큰 하나, 대소문자 구별|다중 메서드는 분리|route|rules.match rules.method
M07|0=|header X-Mode blue|요청 헤더 값 일치|route/headers={X-Mode="blue"}|문자열 일치만 허용|존재·패턴 조건 변환 금지|route|rules.match rules.header
M08|0=|query lane=fast|쿼리 값 일치|route/query={lane="fast"}|form 방식으로 디코딩 후 키마다 하나 이상 일치|중복·빈 값은 추가 확인|route|rules.match rules.query
M09|0=|@write|이름 붙인 복합 AND 조건|route/path="/submit";method="POST";headers={X-Mode="blue"};query={lane="fast"}|같은 표 안에서 전부 만족해야 선택|부분 일치로 POST 전달 금지|route|rules.match rules.method rules.header rules.query
M10|1-|not|조건 집합 부정|—|일반 부정 연산 없음|배타적 분기 재설계|route|
M11|0-|client_ip|신뢰 체인을 따른 주소 분기|—|앞단 신뢰 목록 없음|주소 기반 권한 규칙 누락 금지|route proxy|
M12|0-|remote_ip|직접 연결 주소로 분기|—|경로에 IP 조건 없음|접근 제어 필요 시 이전 보류|route|
M13|1-|expression|CEL 조건식|—|표현식 실행 없음|복합 정책 수동 검토|route|
M14|1~|file|파일 존재에 따른 분기|files/try_files=["/index.html"]|최종 파일 처리기 안의 대체만 가능|존재 여부에 따른 프록시 불가|route files|
M15|1-|header_regexp|헤더 정규식|—|정확한 값만 허용|캡처 사용처 확인|route|
M16|1-|path_regexp|경로 정규식|—|정확한 경로와 접두사만 허용|동적 주소는 별도 설계|route|
M17|1-|protocol|HTTP 버전·스킴 분기|—|경로에서 프로토콜 조건 없음|버전별 다른 경로 수동 검토|route|
M18|0-|tls|TLS 요청 속성 분기|—|사이트 TLS 정책만 제공|인증서 조건 접근 제어 불가|route tls|
M19|1-|url_pattern|URL 구성 요소 패턴|—|URLPattern 미지원|치환 규칙 누락 금지|route|
M20|2-|vars|변수 값 조건|—|요청 변수 미지원|상태 의존성 검토|route|
M21|2-|vars_regexp|변수 정규식|—|검색·캡처 없음|다른 처리기 필요|route|
M22|1=|*|일치하지 않을 때 기본 분기|route/[[site.route]]|무조건 경로는 마지막 한 개만 허용|미등록 호스트에는 적용되지 않음|config route|spa.deep rules.method
U01|0=|redir /old /new?{query} 307|지정 상태와 쿼리 보존 이동|route/redirect="/new";redirect_status=307;preserve_query=true|Kubio 기본 308, 쿼리 명시 필요|클라이언트 재요청의 메서드 보존 확인|route|rules.redirect
U02|1~|redir … html|문서·임의 코드 또는 변수 이동|route/redirect="/new"|고정 경로·URL과 301·302·303·307·308|동적 목적지 수동 검토|route|
U03|0=|rewrite * /target?foo=bar|원점 경로와 쿼리 일괄 교체|route/rewrite="/target";rewrite_query="foo=bar"|생략하면 원래 쿼리 유지, 재매칭 없음|기존 쿼리 전달 범위 확인|route|rules.rewrite
U04|0=|uri strip_prefix /api|접두사 제거와 원래 쿼리 보존|route/path_prefix="/api";strip_prefix=true|일치 경로 기준으로 세그먼트 제거|아래 경로만 원하면 descendants_only 필요|route|spa.slash spa.strip
U05|1-|uri replace / path_regexp / strip_suffix / query|부분 치환·쿼리 항목별 조작|—|고정 경로·쿼리 교체만 제공|동적 변경은 원점으로 이동|route|
U06|0-|method|요청 메서드 변경|—|같은 이름의 TOML 키는 매칭용|쓰기 의미 보존 필요|route|
H01|0=|request_header X-Generation v1|원점 요청에 헤더 지정|route/request_headers={X-Generation="v1"}|인증 후 고정 값 편집|교체 시점의 세대 구분|route|stream-sse-reload stream-ws-reload stream-grpc-reload
H02|0=|reverse_proxy header_up|원점 요청 헤더 교체·삭제|route/request_headers={X-Route="primary"};remove_request_headers=["X-Discard"]|연결·프레이밍 헤더 편집 제한|수신 원장 대조 필요|route proxy|rules.match
H03|0=|reverse_proxy header_down|클라이언트 응답 헤더 교체·삭제|route/response_headers={X-Site="public"};remove_response_headers=["X-Internal"]|고정 값과 필드 단위 삭제|내부 헤더 노출 점검|route|rules.match
H04|0=|header +Set-Cookie|독립 필드 두 줄 추가|route/append_response_headers={Set-Cookie=["a=one","b=two"]}|배열 순서 유지, 다른 편집과 이름 중복 금지|쿠키를 쉼표로 합치지 않음|route|rules.cookies
H05|1-|header ? / > / replace|기본값·지연 적용·정규식 교체|—|동적·조건부 편집 없음|보안 헤더 누락 방지|route|
H06|1=|respond|고정 상태와 본문|route/respond={status=200,body="explicit"}|최종 동작 하나, 200~599|본문 금지 상태 확인|route|rules.route
H07|1-|abort|연결 중단|—|임의 중단 설정 없음|상태 응답으로 바꾸려면 별도 합의|route|
H08|1~|error|오류 처리기로 전달|route/respond={status=404}|일반 상태 응답, 오류 경로 재진입 없음|오류 컨텍스트 치환 불가|route|
H09|0=|handle_errors 404|자원 누락에만 지정 오류 본문|route/errors={404="missing asset"}|파일 경로 전용, 사이트 errors는 원점 응답도 교체 가능|API 404 본문과 구분|route|spa.asset404 spa.api404
H10|1-|intercept|다른 처리기 응답 가로채기|—|후속 경로 실행 없음|원점별 오류 흐름 재설계|route|
H11|1~|request_body max_size|요청 본문 최대 크기|limits/body_bytes=268435456|서버 전체의 바이트 한도|스트리밍 중 초과 시 이미 일부 전송 가능|server/data config|
H12|1-|request_body set|요청 본문 교체|—|프레임 전달만 지원|동적 변환은 원점에서 처리|route|
H13|1~|timeouts|경로별 읽기·쓰기·최소 속도|limits/body_idle_s=60|공통 유휴 제한, 최소 속도 없음|느린 업로드·SSE 별도 확인|server/data config|
H14|2-|push|HTTP/2 서버 푸시|—|푸시 경로 없음|별도 자원 로딩 필요|server|
H15|1?|header +Link|독립 링크 헤더 추가|route/append_response_headers={Link=["</app.css>"]}|Set-Cookie와 Link만, 이름별 1~32개|여러 Link 값은 추가 차등 확인|route|
H16|1~|handle_errors|오류 상태별 고정 페이지|site/errors={502="unavailable"}|경로 오류 체인 대신 상태별 본문 치환, 원점 상태에도 적용|인증 및 원점 오류 본문의 변경 범위 검토|route|
F01|1=|root * ./public|문서 루트 설정|files/root="./public"|TOML 파일 기준, 열린 디렉터리로 제한|절대 경로·설정 위치 확인|config files|spa.root spa.get
F02|0=|file_server|GET·HEAD와 본문 길이|files/root="./public"|일반 파일, MIME과 길이 대조 범위만|미등록 형식·다른 메서드 별도 확인|files|spa.get spa.head
F03|1=|file_server index|디렉터리 인덱스 제공|files/index="index.html"|이름 한 개만 허용|다중 후보 순서 재설계|files|spa.index
F04|0=|try_files {path} /index.html|SPA의 존재하지 않는 주소 대체|files/try_files=["/index.html"]|최대 16개 고정 대체, 프록시로 재매칭 없음|API와 자산을 별도 경로에 먼저 둠|files route|spa.root spa.deep spa.apix spa.asset404 spa.api404
F05|1=|file_server|디렉터리와 파일 끝 슬래시 정규화, 상태와 Location|files/canonical_uris=true|실제 파일 또는 인덱스에 명시적으로 활성화, rewrite·strip_prefix와 조합 불가. GET 본문은 F06 참조|쿼리까지 포함해 목적지 확인|files|spa.dir spa.file
F06|2!|file_server|GET 정규화 이동 본문|files/canonical_uris=true|Caddy의 HTML 안내 대신 빈 본문|본문 의존 클라이언트 변경|files|spa.dir spa.file
F07|1=|file_server|단일 바이트 구간 206|files/root="./public"|다중 범위는 무시|미디어 다중 범위는 이전 보류|files|spa.range
F08|1=|file_server|ETag·수정 시각 재검증|files/root="./public"|각 서버가 발행한 검증자 사용, 값 자체 다름|전환 시 캐시 재검증 고려|files|spa.etag spa.modified
F09|1?|file_server|If-Match·If-Range·416 응답|files/root="./public"|단일 범위만 지원|실제 캐시와 후속 대조|files|
F10|1-|file_server browse|디렉터리 나열|—|목록 생성 없음|인덱스 파일 별도 필요|files|
F11|0-|file_server hide|파일별 노출 제한|—|임의 숨김 패턴 없음|공개 파일만 별도 루트에 배치|files config|
F12|0!|file_server|심볼릭 링크 접근|files/root="./public"|루트 내부 심볼릭 링크도 거절|링크 기반 배포 변경|files|
F13|2-|fs|가상 파일 시스템 선택|—|로컬 디렉터리만 허용|원격 저장소 직접 연결 불가|files|
F14|1-|file_server pass_thru|파일 누락 시 후속 처리|—|최종 파일 동작이며 후속 처리기 없음|대체 순서 수동 구현|files route|
F15|1-|try_files {path} {path}.html|변수 후보와 존재 파일 선택 정책|—|고정 대체 파일만 순서대로 확인|확장자 생략 규칙 검토|files|
E01|1=|encode gzip|gzip 협상·Vary·복원 본문|site/compress=true|두 코덱 함께 활성화, 임계값과 MIME 정책 고정|작은 파일·무압축도 점검|files/encode|spa.gzip
E02|1=|encode zstd|zstd 협상·Vary·복원 본문|site/compress=true|두 코덱 함께 활성화, 동률 zstd 우선|캐시 키 재검토|files/encode|spa.zstd
E03|1?|file_server precompressed gzip zstd|사전 압축 파일 사용|site/compress=true|오래된 파일 제외, 별도 우선순위 없음|같은 본문을 배포 단계에서 확인|files|
E04|2-|file_server precompressed br|Brotli 파일 선택|—|br 없음|정적 자산 재생성|files/encode|
E05|1~|encode minimum_length / match|코덱 수준·응답 필터|site/compress=true|최소 크기와 MIME 목록 고정, SSE 제외|비밀과 사용자 입력을 함께 압축하지 않도록 확인|files/encode|
V01|1~|status 404 / 5xx|응답 코드·상태군 분기|site/errors={404="missing"}|정확한 오류 상태별 본문만 가능, 임의 처리기 선택 불가|프록시 상태군 대체 규칙 분리|route|
V02|1-|header Content-Type text/*|응답 헤더 패턴 분기|—|임의 조건부 응답 매처 없음|헤더별 변환 검토|route|
A01|0=|basic_auth argon2id kubio|단일 사용자 거절·승인과 서비스 원점 격리|route/basic_auth={user="reader",hash="<PHC>"}|한 계정, 해시 비용 제한, Kubio가 자격 헤더 제거|TLS와 모든 보호 경로에 인증 명시|route|stream-sse-deny stream-ws-deny stream-grpc-deny stream-sse-live stream-ws-live stream-grpc-live
A02|0-|basic_auth bcrypt|bcrypt·복수 사용자·사용자명 치환|—|Argon2id 단일 계정만 허용|계정 이전 또는 인증 위임 필요|route|
A03|0~|forward_auth|외부 인증 GET과 거절 전달|route/forward_auth="http://127.0.0.1:9000/auth"|성공 시 응답 헤더 복사 없음|신원 헤더 의존 서비스는 이전 보류|route proxy|
P01|0=|reverse_proxy 127.0.0.1:9000|정적 HTTP 원점으로 요청·본문 전달|route/proxy="http://127.0.0.1:9000"|일반 HTTP 경로, 메서드·쿼리와 서비스 본문 검증|Host 전달 정책 별도 지정|route proxy|rules.match spa.keep rules.forward
P02|0=|reverse_proxy header_up Host {upstream_hostport}|원점 주소를 Host로 설정|route/upstream="api"|Kubio 기본, Caddy는 평문에서 명시|원래 호스트는 X-Forwarded-Host|proxy|spa.keep rules.forward
P03|0=|reverse_proxy|평문 HTTP에서 수신 Host 유지|route/preserve_host=true|HTTP 전용 옵션, TLS와 h2c에 확대 금지|가상 호스트 선택이 달라질 수 있음|route proxy|rules.match
P04|0=|reverse_proxy|X-Forwarded-For·Proto·Host 재구성|route/upstream="api"|실제 피어·호스트·스킴 기준, 추가 주소 헤더 삭제|신뢰 전단이 있으면 P05 확인|proxy|rules.forward
P05|0-|trusted_proxies / client_ip_headers|신뢰 전단 설정|—|전단 IP 범위와 원래 주소 신뢰 기능 없음|주소별 접근 제어 재검토|proxy|
P06|0=|lb_policy round_robin|활성 원점 집합에 분산|P/balance="round_robin"|Kubio 기본, Caddy에서 명시, 같은 원점 순서를 계약하지 않음|세션 고정 불가|proxy|pool.healthy
P07|1~|lb_policy least_conn|가장 덜 바쁜 원점 선택|P/balance="least_conn"|진행 중 요청 수와 순환 동률 처리|다중 스트림 배분 재검증|proxy|
P08|1-|lb_policy random|무작위 원점 선택|—|Caddy 기본과 다른 순환 기본값|같은 분산 방식이 필요하면 이전 보류|proxy|
P09|1-|lb_policy random_choose|무작위 후보 중 부하 비교|—|표본 선택 없음|큰 풀의 분산 특성 다름|proxy|
P10|1-|lb_policy weighted_round_robin|가중 분산|—|중복 대상도 거절|이질적 용량 비율 보장 불가|proxy|
P11|1-|lb_policy first|우선순위 기반 장애 전환|—|고정 주 원점 없음|대기 원점으로도 요청 갈 수 있음|proxy|
P12|0-|lb_policy ip_hash / client_ip_hash|접속자별 원점 고정|—|주소 해시 없음|세션 공유 필요|proxy|
P13|0-|lb_policy uri_hash / query / header|요청값 기반 원점 고정|—|해시와 후속 정책 없음|샤딩 규칙 별도 구현|proxy|
P14|0-|lb_policy cookie|쿠키 세션 고정|—|쿠키 생성·검증 없음|상태 저장형 세션 이전 보류|proxy|
P15|0=|health_uri /health|GET 실패 시 제외, 성공 후 재편입|P/health_path="/health";health_interval_ms=50|2xx 헤더 기준, 제외·복구 집합만 비교|복구 시간은 별도 확인|proxy|pool.healthy pool.exclude pool.recover
P16|1-|health_headers / health_body / health_status / health_passes / health_fails / health_method / health_timeout / health_request_body / health_port / health_upstream / health_follow_redirects|검사 본문·상태·횟수·방법·주소 변경|—|요청 본문·다른 주소·연속 임계값·리다이렉트 추적 없음|기존 점검과 다른 편입 가능|proxy|
P17|0~|fail_duration / max_fails / unhealthy_status / unhealthy_latency|수동 장애 감지|P/fail_timeout_ms=5000|연결 오류·일부 시한·5xx 제외, 능동 검사 시 성공 검사로만 복귀|기존 장애율·지연 임계값 재설계|proxy proxy/observe|
P18|0~|unhealthy_request_count|동시 요청 과부하 제외|P/max_in_flight=128;max_queue=0;queue_timeout_ms=250|대상별 허가와 풀별 유한 대기열|스트림과 터널도 허가 점유|proxy lifetime|
P19|0!|lb_retries / lb_try_duration / lb_retry_match / lb_try_interval|재선택·재전송 조건|P/retries=0;retry_budget_ms=5000|기본 0, 본문 없는 GET·HEAD·OPTIONS만 제한적 허용|비멱등 쓰기 재시도 금지|proxy proxy/transport|
P20|1-|dynamic a / srv / multi|DNS 기반 대상 목록 갱신|—|고정 원점 주소만 설정|서비스 탐색 별도 필요|proxy|
P21|1-|reverse_proxy unix//… / placeholders|Unix 소켓·변수 원점|—|운영자가 지정한 HTTP·HTTPS·h2c만 사용|목적지 열거 필요|proxy|
P22|1-|handle_response / replace_status / copy_response / copy_response_headers|상태·헤더 매칭 후 응답 재처리|—|오류 본문·고정 헤더 이외 응답 체인 없음|인증·오류 처리 흐름 재검토|route|
P23|1-|php_fastcgi|PHP-FPM과 FastCGI 전송|—|HTTP 외 원점 미지원|기존 게이트웨이 유지|proxy/transport|
P24|1!|reverse_proxy method / rewrite|프록시 복제 요청만 변경|route/rewrite="/target"|원래 메서드 유지, 경로 선택 후 최종 처리 전 변환|인증과 원점에 도달한 요청을 구분|route proxy|
T01|0?|transport http tls|원점 HTTPS와 이름·체인 검증|P/targets=["https://origin.test"];ca_file="ca.pem"|CA 파일 지정 시 해당 루트만 사용, HTTPS Host는 대상|실제 원점과 사설 CA 검증 필요|proxy/transport|
T02|0!|tls_insecure_skip_verify|원점 인증서 검증 해제|—|검증 해제 금지|유효한 인증서·이름 필요|proxy/transport|
T03|0-|tls_client_auth / tls_server_name|원점 mTLS·서버 이름 재지정|—|원점 클라이언트 인증서·별도 SNI 없음|mTLS 요구 서비스 이전 불가|proxy/transport|
T04|1~|tls_trust_pool / tls_curves / tls_renegotiation / tls_except_ports|신뢰 원본과 TLS 상세 정책|P/ca_file="ca.pem"|PEM 파일, 고정 암호 정책과 주소별 스킴|기존 PKI 연동 확인|proxy/transport|
T05|1~|keepalive / keepalive_idle_conns_per_host|유휴 연결 재사용|P/max_idle=16;idle_timeout_ms=60000|전송별 풀, 유휴·본문·터널 시한 공유|동시 요청 한도와 별도 조정|proxy/transport|
T06|1~|dial_timeout / response_header_timeout / read_timeout / write_timeout|원점 시한|P/connect_timeout_ms=3000;header_timeout_ms=30000|연결과 업로드도 헤더 예산에 포함, 별도 쓰기 시한 없음|느린 업로드와 SSE 점검|proxy proxy/transport|
T07|1-|proxy_protocol / network_proxy / resolvers / dial_fallback_delay|별도 TCP·DNS·출구 정책|—|기본 연결기 사용|사설 DNS·중계망 확인|proxy/transport|
T08|1!|request_buffers / response_buffers / read_buffer / write_buffer / max_response_header|프록시 버퍼 크기 조정|—|고정 상한과 프레임 전송, 임의 본문 버퍼링 없음|대형 헤더·지연 수신 검증|proxy/transport|
T09|0=|reverse_proxy SSE|첫 이벤트·추가 전송·취소|route/proxy="http://127.0.0.1:9000"|이벤트 스트림 압축 제외, 고정 flush 설정 없음|유휴 시한과 재접속 확인|proxy/transport files/encode|stream-sse-live stream-sse-cancel
T10|0=|reverse_proxy WebSocket|HTTP/1.1 업그레이드·양방향·취소|route/proxy="http://127.0.0.1:9000"|확장 CONNECT 미지원|업그레이드 경로 명시|proxy/transport|stream-ws-live stream-ws-cancel
T11|0=|reverse_proxy h2c://127.0.0.1:9000|gRPC 양방향·트레일러·취소|route/proxy="h2c://127.0.0.1:9000"|평문 HTTP/2 원점은 명시 필요|하위 프로토콜을 확인|proxy/transport server/data|stream-grpc-live stream-grpc-cancel
T12|1~|stream_timeout / stream_close_delay / flush_interval|스트림 종료·갱신 유예·버퍼 플러시|limits/grace_s=4|세대 공통 유예, 개별 절대 시한·플러시 조정 없음|장기 연결 재접속 필요|server/data lifetime proxy/transport|stream-ws-reload
T13|1-|transport http versions 3|원점 HTTP/3|—|클라이언트 수신 측에서만 지원|원점 H1·H2 필요|proxy/transport|
T14|2-|proxy_status_name|특정 증분 전달 거절 응답에 프록시 표시|—|Proxy-Status 생성 옵션 없음|진단 헤더 의존성 확인|proxy|
T15|1~|transport http compression|원점 압축 협상|site/compress=true|응답 코딩은 사이트 단위, 전송기 압축 옵션 없음|이중 압축 및 Vary 확인|files/encode proxy/transport|
L01|0=|tls leaf.pem leaf.key|수동 체인으로 테스트 호스트에 TLS 수신|site/tls={cert="leaf.pem",key="leaf.key"}|SNI와 SAN 확인, 승인된 테스트 CA로 검증|키 파일 보호와 갱신 절차 필요|tls config|stream-sse-live stream-grpc-live
L02|0!|strict_sni_host / default_sni / fallback_sni|요청 Host와 SNI 정책|—|누락된 SNI·미등록 이름 거절, 불일치 421|도메인 프론팅과 IP 직접 TLS 불가|tls server/data|
L03|1?|tls internal|로컬 CA로 HTTPS|site/tls="local"|시스템 신뢰 저장소 자동 등록 없음|격리된 루트를 클라이언트에 지정|tls tls/storage|
L04|0?|auto_https|HTTP에서 HTTPS로 이동|site/tls="auto"|정확한 http_exceptions 경로만 평문 허용|평문 예외와 포트 확인|server/data tls|
L05|0?|tls issuer acme|인증서 자동 발급·갱신|acme/challenge="http-01"|HTTP-01 또는 TLS-ALPN-01, 공개 발급과 갱신 미실행|격리 CA 결과만으로 전환 금지|tls/acme tls/storage|
L06|0-|tls issuer zerossl / eab / preferred_chains|발급 기관 대체·계정 연동·체인 선택|—|공개 발급 기관 자동 전환 없음|장애·계약 정책 재설계|tls/acme|
L07|0-|tls on_demand / get_certificate|요청 시 발급 또는 외부 인증서 선택|—|구성에 명시된 이름만 가능|동적 테넌트 이전 보류|tls|
L08|0-|tls client_auth|클라이언트 인증서 요구와 검증|—|방문자 mTLS 지원 없음|인증 규칙 대체 전 이전 금지|tls|
L09|1~|tls load / certs|인증서 출처 선택|site/tls={cert="leaf.pem",key="leaf.key"}|디렉터리·인라인·확장 저장소 로더 없음|인증서를 개별 명시|tls tls/storage|
L10|1!|storage file_system / pki|인증서와 계정 영속화|—|설정 폴더 아래 .kubio 전용, 다중 인스턴스 공유 금지|발급 주체를 하나로 제한|tls/storage|
L11|1-|tls protocols / ciphers / curves / alpn / match|TLS 협상 세부 정책과 접속 조건|—|rustls 고정 정책, 사용자 지정 핸드셰이크 매처 없음|레거시·필수 암호 정책 확인|tls|
L12|1-|ech / session_tickets / ocsp_stapling|ECH 게시·티켓 키·OCSP 세부 운영|—|해당 설정 인터페이스 없음|인증서 부가 정책 재검토|tls|
L13|0=|servers protocols h1 h2|TLS에서 HTTP/1.1·2 수신|server/https_listen="127.0.0.1:8443"|수신 ALPN 고정, H2 원점 선택은 별도|실제 프로토콜별 스트림 확인|server tls|stream-sse-live stream-grpc-live
L14|1?|servers protocols h3|HTTP/3·Alt-Svc|server/http3=true|기본 빌드에서 명시 활성화, 별도 UDP 필요|UDP 차단 환경과 대체 경로 검증|quic server|
L15|1-|servers protocols h2c|평문 HTTP/2 수신|—|h2c는 원점 주소에만 허용|수신은 TLS 필요|server|
L16|1-|listener_wrappers http_redirect|TLS 포트로 온 평문 이동|—|별도 HTTP 리스너에서만 자동 이동|혼용 포트 점검|server|
L17|0~|auto_https off / disable_redirects / disable_certs|자동 HTTPS 기능을 개별 제어|site/tls="off"|사이트 TLS 전체를 끄거나 수동 인증서와 http_exceptions로 제한|보호된 경로의 평문 노출 방지|tls server/data|
L18|1-|tls_automate_names / key_type / renewal_window_ratio / renew_interval / cert_lifetime|인증서 대상·키·갱신 정책 조정|—|구성된 사이트와 내장 갱신 정책만 사용|내부 PKI 요구사항 확인|tls tls/acme|
L19|1~|local_certs / skip_install_trust / pki|로컬 CA와 신뢰 관리|site/tls="local"|로컬 루트 직접 관리, 중간 CA 구성·OS 자동 등록 없음|테스트 루트와 개인키 분리|tls tls/storage|
L20|1~|acme_ca / acme_ca_root / tls_resolvers / email|ACME 원본과 계정 운영|acme/directory="https://127.0.0.1:14000/dir";ca_cert="root.pem"|격리 시험용 루프백과 CA 파일만, 임의 URL·계정 옵션 없음|사내 CA와 별도 검증 필요|tls/acme|
O01|1~|log|접근 기록|server/access_log=true|전역 선택형 JSON, 비밀과 원문 URL 제외|기존 수집기 스키마 변경|server/data server/observe|
O02|1-|log_append|로그에 필드 추가|—|고정 필드로 제한|임의 식별자 의존성 검토|server/data|
O03|1-|log_skip|선택적 기록 생략|—|요청별 예외 없음|발생량과 버퍼 점검|server/data|
O04|1-|log_name|조건별 로거 분리|—|고정 표준 오류 출력|서비스별 수집기 필터 필요|server/data|
O05|2-|log_level|요청별 로그 수준 지정|—|요청 로그 수준 재정의 불가|경보 필터 재작성|server/data|
O06|1-|log output / format / filter|매체·순환·인코딩·필드 필터|—|JSON과 고정 보호 정책, 내장 회전 없음|보관·회전은 외부 처리|server/data server|
O07|1!|metrics|Prometheus 지표 노출|—|Unix 소켓의 kubio metrics, 공개 핸들러 없음|보호된 로컬 수집기 필요|server/observe server/admin|
O08|2-|tracing|분산 추적 전송|—|요청 번호와 로컬 통계만 제공|외부 추적 필수 사이트 검토|server/data|
O09|2-|events|사건 구독과 자동화 실행|—|운영 로그만 발행|외부 감시기 필요|server/observe proxy/observe|
O10|0=|caddy reload|이전 스트림 보존과 새 요청 전환|limits/grace_s=4|같은 포트·유예 안에서 확인, CLI와 관리 주소 다름|활성 연결 도중의 인증 철회는 별도 검토|server/admin server lifetime|stream-sse-reload stream-ws-reload stream-grpc-reload
O11|0!|admin / config / persist_config|관리 API와 설정 저장|—|로컬 Unix 소켓 CLI, 원격 JSON 부분 수정·자동 저장 없음|배포 전 원본 TOML과 복원본 관리|server/admin main|
O12|1-|config load / import|원격 구성 가져오기|—|로컬 파일만 읽음|설정 전달 절차 변경|config main|
O13|0~|grace_period / shutdown_delay|종료 유예와 준비 상태|limits/grace_s=30|세대별 유예와 종료 공통, 별도 지연 없음|배포 종료 기한과 조정|lifetime server|
O14|1~|servers max_header_size / timeouts|수신 연결·헤더·스트림 제한|limits/header_bytes=32768;header_timeout_s=10;streams=100|프로세스 공통, 한도 변경 시 재시작|HTTP 버전별 한도 확인|config server|
O15|2-|debug / servers name / trace|디버그·리스너 이름|—|서버별 이름·관리 프로파일 설정 없음, 주소는 S04|기존 관리 도구 점검|main config|
O16|1!|log_credentials|접근 기록에 자격 정보 포함|—|토큰·쿠키·비밀 쿼리 비기록|로그 수집 요구사항 별도 확인|server/data|
O17|1-|servers keepalive_interval / keepalive_idle / keepalive_count / 0rtt|연결 유지·재개 조정|—|TCP·QUIC 옵션 별도 조정 없음|재전송 안전성과 유휴 자원 검토|server quic|
O18|1-|servers expected_dot_headers / expected_underscore_headers|구분자 있는 요청 필드 정책|—|허용 목록 인터페이스 없음|원점이 해석하는 헤더 확인|server/data proxy|
O19|1-|servers enable_full_duplex|요청과 응답의 양방향 전송 제어|—|프레임 전송은 제공, 전역 전환 옵션 없음|HTTP/1.1 조기 응답 별도 검증|server/data proxy/transport|
O20|2-|metrics per_host / otlp|호스트별 통계·전송|—|제한된 레이블의 계수와 로컬 수집만 제공|계측 기반 경보 재설계|server/observe|
Z01|2*|acme_server|별도 ACME 서비스 제공|—|인증서 발급 클라이언트만 범위에 포함|기존 CA 서비스 유지|tls/acme|
Z02|0*|tls dns <provider>|DNS 공급자와 와일드카드 자동 발급|—|이 참조판에 공급자 모듈 없음, Kubio DNS-01 미지원|수동 인증서 또는 기존 발급기 유지|tls/acme|
Z03|2*|외부 Caddy 모듈·별도 프로토콜 서버|비표준 모듈과 독립 서버 실행|—|동적 플러그인과 별도 프로토콜은 대상 외|참조판 모듈 목록부터 고정|main|
"""

# The Caddyfile parser also synthesizes routes, so directives do not correspond
# one-to-one with the handler modules in "caddy list-modules".
MODULES = """
S01 http
S04 caddy.listeners.tls
S05 caddy.listeners.proxy_protocol
S08 caddy.adapters.caddyfile
R02 http.handlers.subroute
R06 http.handlers.map
R07 http.handlers.vars
R08 http.handlers.templates
S07 http.handlers.invoke
H03 http.handlers.headers
H06 http.handlers.static_response
H08 http.handlers.error
H10 http.handlers.intercept
H11 http.handlers.request_body
H13 http.handlers.timeouts
H14 http.handlers.push
F02 http.handlers.file_server
F13 caddy.filesystems
E01 http.handlers.encode http.encoders.gzip
E02 http.encoders.zstd
E03 http.precompressed.gzip http.precompressed.zstd
E04 http.precompressed.br
A01 http.authentication.providers.http_basic http.authentication.hashes.argon2id http.handlers.authentication
A02 http.authentication.hashes.bcrypt
P01 http.handlers.reverse_proxy http.reverse_proxy.transport.http
P05 http.ip_sources.static
P20 http.reverse_proxy.upstreams.*
P22 http.handlers.copy_response http.handlers.copy_response_headers
P23 http.reverse_proxy.transport.fastcgi
T01 tls.ca_pool.source.file
T04 tls.ca_pool.source.*
T07 caddy.network_proxy.*
U03 http.handlers.rewrite
L01 tls tls.certificates.load_files
L02 tls.handshake_match.sni
L03 tls.issuance.internal
L05 tls.certificates.automate tls.issuance.acme
L06 tls.issuance.zerossl
L07 tls.get_certificate.* tls.permission.http
L08 tls.client_auth.* tls.leaf_cert_loader.*
L09 tls.certificates.*
L10 pki caddy.storage.file_system admin.api.pki
L11 tls.handshake_match.*
L12 tls.ech.* tls.stek.*
L16 caddy.listeners.http_redirect
O01 caddy.logging.encoders.json caddy.logging.writers.stderr
O02 http.handlers.log_append
O06 caddy.logging.*
O07 admin.api.metrics http.handlers.metrics admin.api.reverse_proxy
O08 http.handlers.tracing
O09 events
O11 admin.api.load
O12 caddy.config_loaders.http
Z01 http.handlers.acme_server
"""

TABLES = {
    "site": "[[site]]",
    "route": "[[site.route]]",
    "files": "[site.route.files]",
    "P": "[upstream.api]",
    "server": "[server]",
    "limits": "[server.limits]",
    "acme": "[server.acme]",
}


# These snippets are parser inputs only. "adapt" without --validate does not
# provision modules. In particular acme_server never starts or writes state.
DIRECTIVE_INPUTS = """
abort
acme_server
basic_auth argon2id kubio {;reader {env.KUBIO_DUMMY};}
bind 127.0.0.1
encode zstd gzip
error "missing" 404
file_server
forward_auth 127.0.0.1:19000 {;uri /auth;}
fs m22
handle /api {;respond "ok";}
handle_errors 404 {;respond "missing" 404;}
handle_path /api/* {;respond "ok";}
header X-Site ok
import source
intercept {;@missing status 404;replace_status @missing 410;}
invoke source
log
log_append test m22
log_skip /health
log_name integration
log_level /health DEBUG
map {host} {value} {;default x;}
method POST
metrics /metrics
php_fastcgi 127.0.0.1:19000
push / /style.css
redir /old /new 307
request_body {;max_size 1024;}
request_header X-Test m22
respond "ok"
reverse_proxy 127.0.0.1:19000
rewrite /a /b?foo=bar
root * ./public
route {;respond "ok";redir * /other;}
templates
timeouts {;read_timeout 10s 1024;}
tls internal
tracing
try_files {path} /index.html
uri strip_prefix /api
vars token x
"""
MATCHER_INPUTS = """
client_ip 127.0.0.1
expression true
file {path}
header X-Test m22
header_regexp X-Test ^m22$
host localhost
method POST
not path /api
path /api/*
path_regexp ^/api
protocol http
query lane=fast
remote_ip 127.0.0.1
tls
url_pattern /users/:id
vars {http.vars.token} x
vars_regexp {http.vars.token} ^x$
"""


def probes():
    configs = {}
    for kind, lines in (("directive", DIRECTIVE_INPUTS), ("matcher", MATCHER_INPUTS)):
        for line in lines.strip().splitlines():
            head = line.split()[0]
            start = {
                "invoke": '&(source) {\n\trespond "ok"\n}\n',
                "import": '(source) {\n\trespond "ok"\n}\n',
            }.get(head, "")
            secure = head == "tls" or head == "acme_server"
            host = "https://localhost:18443" if secure else "http://localhost:18080"
            if head != "bind":
                line = "bind 127.0.0.1;" + (
                    f"@m {line};respond @m ok" if kind == "matcher" else line
                )
            body = line.replace(";", "\n\t")
            configs[kind + "." + head] = (
                "{\n\tadmin off\n\tauto_https off\n\tpersist_config off\n}\n"
                f"{start}{host} {{\n\t{body}\n}}\n"
            )
    for key, match in (
        ("status", "status 5xx"),
        ("header", "header Content-Type text/*"),
    ):
        configs["response." + key] = configs["directive.intercept"].replace(
            "status 404", match
        )
    for token in [
        "random",
        "random_choose",
        "round_robin",
        "weighted_round_robin",
        "first",
        "least_conn",
        "ip_hash",
        "client_ip_hash",
        "uri_hash",
        "query",
        "header",
        "cookie",
    ]:
        params = {
            "random_choose": " 2",
            "weighted_round_robin": " 2 1",
            "query": " region",
            "header": " X-Test",
        }.get(token, "")
        configs["lb_policy." + token] = configs["directive.reverse_proxy"].replace(
            "127.0.0.1:19000",
            "127.0.0.1:19000 127.0.0.1:19001 {\n\t\tlb_policy "
            + token
            + params
            + "\n\t}",
        )
    return configs


def adapt(binary, data):
    if hashlib.sha256(binary.read_bytes()).hexdigest() != CADDY_SHA:
        raise ValueError("unexpected Caddy binary")
    work = Path(os.environ["KUBIO_WORK"])
    cases = {}
    with tempfile.TemporaryDirectory(dir=work) as scratch:
        for key, source in probes().items():
            result = subprocess.run(
                [
                    str(binary.resolve()),
                    "adapt",
                    "--adapter",
                    "caddyfile",
                    "--config",
                    "-",
                ],
                cwd=scratch,
                env={
                    "HOME": scratch,
                    "XDG_DATA_HOME": scratch,
                    "XDG_CONFIG_HOME": scratch,
                    "TMPDIR": scratch,
                },
                input=source,
                check=False,
                capture_output=True,
                text=True,
                timeout=3,
            )
            if result.returncode:
                raise ValueError(f"{key}: {result.stderr}")
            cases[key] = {"source": source, "adapted": json.loads(result.stdout)}
    ledger = {"caddy_sha256": CADDY_SHA, "cases": cases}
    with (data / "adapter.json").open("x") as dst:
        json.dump(ledger, dst, indent=2)
        dst.write("\n")


def static_index(data, rows, modules):
    parser = json.loads((data / "adapter.json").read_text())
    configured = probes()
    if (
        parser["caddy_sha256"] != CADDY_SHA
        or {k: v["source"] for k, v in parser["cases"].items()} != configured
        or not all(
            row["adapted"]["apps"]["http"]["servers"]
            for row in parser["cases"].values()
        )
    ):
        raise ValueError("Caddy adapter results missing or different")
    for case_id, case in parser["cases"].items():
        group, tag = case_id.split(".")
        server = case["adapted"]["apps"]["http"]["servers"]["srv0"]
        bound = server["listen"]
        if (
            not server["automatic_https"]["disable"]
            or len(bound) != 1
            or not bound[0].startswith("127.0.0.1:")
        ):
            raise ValueError(f"unexpected listener {case_id}")
        if group == "directive":
            continue
        route = server["routes"][0]["handle"][0]["routes"][0]
        if group == "matcher" and tag not in route["match"][0]:
            raise ValueError(f"matcher not adapted {tag}")
        if group == "response":
            cond = route["handle"][0]["handle_response"][0]["match"]
            if ("headers" if tag == "header" else "status_code") not in cond:
                raise ValueError(f"response matcher not adapted {tag}")
        if (
            group == "lb_policy"
            and route["handle"][0]["load_balancing"]["selection_policy"]["policy"]
            != tag
        ):
            raise ValueError(f"policy not adapted {tag}")
    for row in rows.values():
        row["adapter_ids"] = [f"directive.{name}" for name in row["directives"]]
        if row["id"].startswith("M"):
            tag = row["caddy"].split()[0]
            if "http.matchers." + tag in modules:
                row["adapter_ids"].append("matcher." + tag)
        if row["id"][0] == "V":
            row["adapter_ids"].append("response." + row["caddy"].split()[0])
    for module, feature in modules.items():
        if module.startswith("http.reverse_proxy.selection_policies."):
            rows[feature]["adapter_ids"].append("lb_policy." + module.split(".")[-1])
    if {a for row in rows.values() for a in row["adapter_ids"]} != configured.keys():
        raise ValueError("reference directives or matchers missing from matrix")


def catalog():
    """Keep examples local to one TOML table. Parse only data, never Caddy code."""
    rows = {}
    for line in CATALOG.strip().splitlines():
        key, policy, token, meaning, toml, difference, impact, src, ids = line.split(
            "|"
        )
        if key in rows or not all((meaning, token, difference, impact, src)):
            raise ValueError(f"ambiguous feature {key}")
        fragment = None
        if toml != "—":
            section, value = toml.split("/", 1)
            fragment = TABLES[section]
            if value != fragment:
                fragment += "\n" + value.replace(";", "\n")
            tomllib.loads(fragment)
        files = [f"src/{stem}.rs" for stem in src.split()]
        if not all((ROOT / f).is_file() for f in files):
            raise ValueError(f"evidence moved for {key}")
        first = token.split()[0]
        directives = []
        if key == "R01":
            directives = ["redir", "respond"]
        elif key[0] in {"P", "T"}:
            directives = ["php_fastcgi"] if key == "P23" else ["reverse_proxy"]
        elif key[0] not in {"M", "V"} and first in DIRECTIVES:
            directives = [first]
        url = BASE + SECTIONS[key[0]][1]
        if key in {"O10", "O11"}:
            url = BASE + "api"
        elif key in {
            "R05",
            "S05",
            "S09",
            "L02",
            "L12",
            "L13",
            "L14",
            "L15",
            "L16",
            "L17",
            "L18",
            "L19",
            "L20",
            "O20",
        }:
            url = BASE + "caddyfile/options"
        elif key == "S10":
            url = BASE + "caddyfile/concepts"
        elif len(directives) == 1:
            url = BASE + "caddyfile/directives/" + directives[0]
        rows[key] = {
            "id": key,
            "group": SECTIONS[key[0]][0],
            "priority": "P" + policy[0],
            "caddy": token,
            "directives": directives,
            "reference": url,
            "meaning": meaning,
            "toml": fragment,
            "difference": difference,
            "impact": impact,
            "source": files,
            "case_ids": ids.split(),
            "policy": policy[1],
        }
    missing = DIRECTIVES - {tag for row in rows.values() for tag in row["directives"]}
    if missing:
        raise ValueError(f"missing HTTP site directives {sorted(missing)}")
    return rows


def module_index(data, rows):
    """Index primary feature by module including adapter-only features separately."""
    names = (data / "modules.txt").read_text().splitlines()
    version = (data / "version.txt").read_text().split()[0]
    if version != "v2.11.9" or names[-1].strip() != "Standard modules: 136":
        raise ValueError("wrong Caddy build")
    modules = names[:-2]
    manifest = (data / "caddy.modules").read_text().splitlines()
    if len(set(modules)) != 136 or manifest[:-2] != [f"{m} {version}" for m in modules]:
        raise ValueError("unexpected module list or provider")
    index = {}
    for line in MODULES.strip().splitlines():
        key, *patterns = line.split()
        for p in patterns:
            for m in modules:
                if p == m or (p.endswith("*") and m.startswith(p[:-1])):
                    index.setdefault(m, key)
    for m in modules:
        if m.startswith("http.matchers."):
            tag = m.split(".")[-1]
            index[m] = next(
                k
                for k, row in rows.items()
                if k[0] == "M" and row["caddy"].split()[0] == tag
            )
        if m.startswith("http.reverse_proxy.selection_policies."):
            tag = m.split(".")[-1]
            index[m] = next(
                k
                for k, row in rows.items()
                if row["caddy"].startswith("lb_policy ") and tag in row["caddy"].split()
            )
    if index.keys() != set(modules) or not set(index.values()) <= rows.keys():
        raise ValueError(f"unmapped module {set(modules) - index.keys()}")
    return {name: index[name] for name in modules}


def add_evidence(rows, cases):
    if {case for row in rows.values() for case in row["case_ids"]} != cases.keys():
        raise ValueError("case inventory differs from feature links")
    for case, status in cases.items():
        if set(status) != set("BCX") or any(
            type(v) is not bool for v in status.values()
        ):
            raise ValueError(f"incomplete case {case}")
    for row in rows.values():
        contract = row["case_ids"]
        policy = row.pop("policy")
        if policy == "=" and not contract:
            raise ValueError(f"no measured evidence for {row['id']}")
        for arm, label in (("B", "before"), ("X", "after")):
            passed = all(cases[case][arm] and cases[case]["C"] for case in contract)
            row[label] = STATES[policy if passed else "~"]


def read_results(data):
    reference = json.loads((ROOT / "bench/results/m20/manifest.json").read_text())
    sites = json.loads((data / "sites.json").read_text())
    streams = json.loads((data / "streams.json").read_text())
    hashes = sites["sha256"]
    if (
        hashes != streams["plan"]["sha256"]
        or set(hashes) != set("BCX")
        or hashes["C"] != CADDY_SHA
        or reference["executables"]["C"]["sha256"] != CADDY_SHA
        or CADDY_SHA not in (data / "environment.txt").read_text()
    ):
        raise ValueError("inconsistent reference or product binaries")
    if (
        not streams["complete"]
        or sites["arms"] != "CBX"
        or sites["cases"].keys() & streams["cases"].keys()
    ):
        raise ValueError("missing or ambiguous contract")
    cases = {}
    for name, verdict in sites["cases"].items():
        cases[name] = {}
        for arm in "BCX":
            outcome = verdict[arm]
            if outcome["pass"] != (not outcome["failures"]):
                raise ValueError(f"inconsistent verdict {name} {arm}")
            cases[name][arm] = outcome["pass"]
    cases.update(streams["cases"])
    return hashes, cases


def build(data):
    rows = catalog()
    modules = module_index(data, rows)
    static_index(data, rows, modules)
    hashes, cases = read_results(data)
    add_evidence(rows, cases)
    return {
        "schema": "kubio.m22.compatibility.v1",
        "caddy_version": (data / "version.txt").read_text().strip(),
        "binary_sha256": hashes,
        "reference_evidence": {
            name: hashlib.sha256((data / name).read_bytes()).hexdigest()
            for name in (
                "adapter.json",
                "modules.txt",
                "caddy.modules",
                "version.txt",
                "sites.json",
                "streams.json",
            )
        },
        "module_to_feature": modules,
        "feature_count": len(rows),
        "adapter_count": len(probes()),
        "directive_count": len(DIRECTIVES),
        "matcher_count": sum(m.startswith("http.matchers.") for m in modules),
        "before": dict(Counter(r["before"] for r in rows.values())),
        "after": dict(Counter(r["after"] for r in rows.values())),
        "features": list(rows.values()),
        "case_count": len(cases),
        "passed": {k: sum(row[k] for row in cases.values()) for k in "BCX"},
        "case_outcomes": cases,
    }


def markdown(result):
    hashes = result["binary_sha256"]
    counts = result["passed"]
    cases = result["case_count"]
    md = [
        "# M22 · Caddy 사이트 이식 판단표",
        "",
        (
            f"[참조판 v2.11.9](https://github.com/caddyserver/caddy/releases/tag/v2.11.9)의 "
            f"[표준 모듈](../bench/results/m22/modules.txt) {len(result['module_to_feature'])}개를 기능 ID에 연결했다. "
            f"Caddy 실행 파일의 SHA-256은 `{hashes['C']}`로 [M20](../bench/results/m20/manifest.json)과 같다."
        ),
        (
            f"[사이트 지시어]({BASE}caddyfile/directives) {result['directive_count']}개와 "
            f"[요청 매처]({BASE}caddyfile/matchers) {result['matcher_count']}개를 포함한다. "
            "같은 모듈이 여러 처리에 관여하면 대표 ID를 [JSON](m22-matrix.json)에 기록했다. "
            "개별 전역 옵션·플러그인 인자 전체의 문법은 별도로 검토한다."
        ),
        "",
        (
            f"참조판의 [파서 검사 {result['adapter_count']}건](../bench/results/m22/adapter.json)에서는 "
            f"위 지시어와 요청 매처, [응답 매처]({BASE}caddyfile/response-matchers) 2개와 "
            f"[원점 선택 정책]({BASE}caddyfile/directives/reverse_proxy) 12개를 각각 `caddy adapt`로 변환했다. "
            "참조판이 예시 문법을 모두 수락했다. 이 단계에서는 모듈을 기동하지 않았다. "
            "JSON의 `adapter_ids`는 관련 문법의 예시를, `case_ids`는 실제 차등 사례를 가리킨다."
        ),
        "",
        "## 판정 읽기",
        "",
        (
            f"기능 {result['feature_count']}개를 분류했다. 실제 요청 사례 {cases}개 중 "
            f"참조판 C는 {counts['C']}개, M21 B는 {counts['B']}개, M22 X는 {counts['X']}개를 통과했다. "
            "한 사례로 여러 기능을 확인하며 일부 사례는 여러 요청과 취소·복구 절차를 포함한다."
        ),
        "",
        "| 판정 | B | X |",
        "|---|---:|---:|",
        *[
            f"| {s} | {result['before'].get(s, 0)} | {result['after'].get(s, 0)} |"
            for s in STATES.values()
        ],
        "",
        (
            "- 실측 일치는 명시한 입력과 관찰 항목에 한정된다. 연결된 사례가 하나라도 실패하면 해당 묶음은 부분 지원으로 남긴다. "
            "예를 들어 쓰기 요청에서 원점이 받은 Host만 달라도 같은 요청을 쓴 매처 행이 함께 영향을 받는다. 개별 원인은 원장의 `failures`에서 확인한다."
        ),
        (
            "- 부분 지원은 일부 동작이나 조합만 가능하다. 의도된 차이는 별도 정책 또는 응답 차이를 유지한다. "
            "미지원은 대응 동작이 없다. 미검증은 구현 경로가 있으나 이번에 쌍으로 확인하지 못했다. 범위 밖은 비교 대상에서 제외한다."
        ),
        (
            "- 사례가 없는 행은 코드와 설정 범위의 검토 결과다. P0은 경로·권한·데이터·가용성에 직접 영향을 주는 항목이다. "
            "P1은 운영과 기능 검토, P2는 부가 기능 검토가 필요하다. 우선순위와 통과 여부를 분리한다."
        ),
        (
            "- TOML은 선택한 옵션을 설명하는 조각이다. 실행하려면 "
            "[사이트](../examples/m22/sites/)와 [스트리밍](../examples/m22/streams/)의 전체 설정을 사용한다. "
            "M23에서는 실측 범위 밖의 조건과 모듈을 만나면 자동 변환을 중단하고 원본과 영향을 표시하는 방식을 권장한다."
        ),
        "",
        (
            "[사례별 사이트 계약과 원장](../bench/results/m22/sites.json) · "
            "[스트리밍 원장](../bench/results/m22/streams.json) · "
            "[재현 절차](../bench/results/m22/reproduce.md) · [생성기](../bench/m22_matrix.py)"
        ),
        "",
        (
            f"참조 사이트의 [구성 패턴]({BASE}caddyfile/patterns)과 "
            f"[접두사 제거]({BASE}caddyfile/directives/handle_path)는 선언 순서로 풀어서 옮긴다. "
            "기본 정렬과 route의 내부 순서는 다른 사례로 검증한다. "
            "버전별 판정은 고정한 실행 파일의 변환·검증과 요청 기록을 따른다."
        ),
        "",
        " | ".join(
            f"[{title}](#{title.lower().replace(' ', '-')})"
            for title, _ in SECTIONS.values()
        ),
    ]
    for code, (title, url) in SECTIONS.items():
        md.extend(
            [
                "",
                f"## [{title}]({BASE}{url})",
                "",
                "| ID | Caddy와 의미 | Kubio TOML | 차이와 영향 | 근거와 사례 | B → X |",
                "|---|---|---|---|---|---|",
            ]
        )
        for row in result["features"]:
            if row["id"][0] != code:
                continue
            fragment = "<br>".join(f"`{s}`" for s in (row["toml"] or "").splitlines())
            files = " ".join(f"[{Path(f).stem}](../{f})" for f in row["source"])
            checks = " ".join(f"`{case}`" for case in row["case_ids"])
            adapters = " ".join(f"`{case}`" for case in row["adapter_ids"])
            if adapters:
                files += "<br>" + adapters
            md.append(
                f"| {row['id']} {row['priority']} | [`{row['caddy']}`]({row['reference']})<br>{row['meaning']}"
                f" | {fragment or '—'} | {row['difference']}<br>{row['impact']}"
                f" | {files}<br>{checks or '대조 없음'} | {row['before']} → {row['after']} |"
            )
    return "\n".join(md) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DATA)
    parser.add_argument("--output", type=Path, default=DOCS)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true")
    action.add_argument("--adapt", type=Path, help="capture static reference only")
    args = parser.parse_args()
    if args.adapt:
        adapt(args.adapt, args.data)
        return
    result = build(args.data)
    for kind, content in (
        ("json", json.dumps(result, ensure_ascii=False, indent=2) + "\n"),
        ("md", markdown(result)),
    ):
        dest = args.output / f"m22-matrix.{kind}"
        if args.check:
            if dest.read_text() != content:
                raise SystemExit(f"stale compatibility inventory {dest}")
        else:
            dest.write_text(content)
    print(
        {
            k: result[k]
            for k in ("feature_count", "case_count", "passed", "before", "after")
        }
    )


if __name__ == "__main__":
    main()
