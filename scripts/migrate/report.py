"""Source trace with a closed code vocabulary. Never format arguments or parser errors."""

import json
import re
from importlib.resources import files

from .counting import POLICY
from .parser import walk

INDEX = json.loads(files(__package__).joinpath("rules.json").read_text("utf-8"))
RULES = INDEX["rules"]
BLOCK = ("invalid", "unsupported", "mapping_required")
PROBLEMS = {
    "limit": (
        "상속 규칙과 보고서 확장 한도를 초과했습니다.",
        "독립적인 사이트로 분리하고 입력 크기와 중첩 수준을 확인하세요.",
    ),
    "probe_path_required": (
        "같은 reverse_proxy에 유효한 health_uri가 없어 점검 대상과 시한을 연결할 수 없습니다.",
        "능동 점검을 의도했다면 해당 원점에서 제공하는 health_uri를 지정하세요. 경로를 추정해 점검을 켜지 않습니다.",
    ),
    "probe_path": (
        "점검 경로가 모호하거나 쿼리·치환을 포함해 다른 원점을 제외할 수 있습니다.",
        "health_uri에는 쿼리 없는 고정 절대 경로 하나를 사용하고 원점의 2xx 응답을 확인하세요.",
    ),
    "probe_context": (
        "이 위치나 전송 방식에서 해당 원점의 능동 점검을 보존할 수 없습니다.",
        "고정 HTTP 원점의 reverse_proxy 블록 안에서 health_uri와 함께 사용하세요.",
    ),
    "probe_host_port": (
        "HTTP 80번 원점의 점검 Host에서 포트가 생략되어 다른 가상 호스트가 응답할 수 있습니다.",
        "기존 서비스를 유지하세요. 점검 Host를 보존할 수 있는 원점 구성을 확인한 후 다시 분석하세요.",
    ),
    "probe_policy": (
        "점검 요청이나 성공 기준이 바뀌어 장애 판정이 달라집니다.",
        "기존 정책을 유지하세요. 본문 검사·별도 점검 주소·리다이렉트 추적은 자동 변환할 수 없습니다.",
    ),
    "probe_threshold": (
        "점검 횟수가 올바른 양의 정수가 아닙니다.",
        "1~65535 범위의 양의 정수 하나를 확인하세요. 2회 이상은 집계 정책을 명시해야 합니다.",
    ),
    "probe_passes_semantics": (
        "2회 이상이면 복귀 시점이 달라질 수 있습니다. 예를 들어 2회 설정에서 제외 후 성공·실패·성공이면 Caddy 2.11.9는 세 번째에 복귀하고 Kubio는 제외를 유지합니다.",
        "compare로 복귀 단계를 대조하세요. 전환 사이 누적을 선택하려면 --probe-counting caddy-2.11.9로 다시 검사하세요.",
    ),
    "probe_fails_semantics": (
        "2회 이상이면 제외 시점이 달라질 수 있습니다. 예를 들어 2회 설정에서 실패·성공·실패이면 Caddy 2.11.9는 세 번째에 제외하고 Kubio는 가용 상태를 유지합니다.",
        "compare로 제외 단계를 대조하세요. 전환 사이 누적을 선택하려면 --probe-counting caddy-2.11.9로 다시 검사하세요.",
    ),
    "probe_method": (
        "점검 메서드 또는 인자 수가 달라 같은 경로도 다른 결과를 낼 수 있습니다.",
        "본문 없는 GET 또는 HEAD 하나를 명시할 수 있는지 원점에서 확인하세요.",
    ),
    "probe_status": (
        "기대 상태가 모호하거나 최종 헤더의 상태를 판정할 수 없습니다.",
        "200~599의 정확한 코드 또는 2xx·3xx·4xx·5xx 중 하나만 명시하고 이동 대상을 추적하지 않는지 확인하세요.",
    ),
    "probe_headers": (
        "점검 헤더 블록이 비어 있거나 안전하게 이식할 수 없는 항목을 포함합니다.",
        "인자 없이 블록 하나를 열고 각 항목의 진단을 확인하세요. 헤더가 필요한 서비스는 검증 전까지 유지하세요.",
    ),
    "probe_header_shape": (
        "헤더 한 줄에 여러 값이 있거나 단일 값이 없습니다.",
        "정적 값 하나만 사용하고 공백을 포함하면 따옴표로 감싸세요. 중첩 블록은 지원하지 않습니다.",
    ),
    "probe_header_name": (
        "허용 목록 밖의 점검 헤더는 자격 정보, 대상 또는 전송 의미를 바꿀 수 있습니다.",
        "기존 점검을 유지하세요. 허용 목록과 원점의 헤더 요구 사항을 확인하세요.",
    ),
    "probe_header_value": (
        "점검 헤더 값이 동적이거나 단일 정적 값으로 보존할 수 없습니다.",
        "앞뒤 공백, 쉼표, 중괄호, 달러 기호가 없는 출력 가능 ASCII 1~256바이트만 사용하세요.",
    ),
    "duplicate_probe_header": (
        "대소문자를 구분하지 않는 같은 점검 헤더가 여러 번 지정됐습니다.",
        "원점이 단일 값으로 같은 판정을 하는지 확인하세요. 다중값은 합치거나 버리지 않습니다.",
    ),
    "probe_duration": (
        "단위나 정밀도가 지원 범위를 벗어나 점검 주기나 시한을 보존할 수 없습니다.",
        "ms, s, m, h 중 한 단위로 1~3,600,000ms 범위의 정수 밀리초가 되는 값 하나를 지정하세요.",
    ),
    "duplicate_probe_option": (
        "같은 원점 풀에 중복된 점검 설정이 있어 적용할 값을 확정할 수 없습니다.",
        "해당 reverse_proxy에서 각 점검 옵션을 한 번만 명시하고 점검 경로와 시한을 확인하세요.",
    ),
    "stream_deadline": (
        "전역 유예와 스트림별 교체 지연이 달라 기존 연결의 종료 시점이 바뀝니다.",
        "교체와 종료에 같은 초 단위를 쓸 수 있는지 확인하고 장기 연결로 대조하세요.",
    ),
    "http_listener": (
        "Kubio는 TLS 전용 사이트도 HTTP 이동 리스너가 필요합니다.",
        "--http-listen 127.0.0.1:포트로 사용하지 않는 루프백 주소를 정하고 HTTP에서 보호 본문이 노출되지 않는지 확인하세요.",
    ),
    "root_mapping": (
        "작업 디렉터리를 문서 루트로 추정하면 다른 파일이 노출될 수 있습니다.",
        "명시적 root 또는 --root로 한 디렉터리를 지정하고 누락 파일을 확인하세요.",
    ),
    "tls": (
        "인증서 또는 신뢰 정책의 동일성을 보장할 수 없습니다.",
        "기존 TLS 정책을 유지하세요. 수동 체인·키 한 쌍과 h1 h2 정책만 변환합니다.",
    ),
    "session_input": (
        "인증 서버가 추가 요청 헤더나 원점이 기존 신원 필드에 의존하는지 Caddyfile만으로 판단할 수 없습니다.",
        "표시한 입력만으로 동일하게 승인·거절하며 신원 필드 차이를 수용할 수 있는 경우에만 --auth-input session으로 재검사하세요.",
    ),
    "session_scope": (
        "외부 인증 범위나 실행 순서가 달라져 보호된 요청이 인증을 건너뛸 수 있습니다.",
        "수동 TLS 한 사이트에 명시적 route를 사용하세요. 공개 분기가 필요하면 정확 경로 또는 /prefix/*의 handle 안에 보호 route를 넣고 공개 handle을 마지막에 두세요.",
    ),
    "session_rewrite": (
        "검증 URI나 업무 경로가 바뀌거나 재작성이 여러 번 적용될 수 있습니다.",
        "route에서 고정 rewrite * /경로를 인증 직전 또는 두 자격 제거 직후 한 번만 사용하세요. 접두사 제거는 handle_path 또는 승인 후 일치하는 uri strip_prefix 한 번만 지원합니다.",
    ),
    "session_basic": (
        "Basic과 외부 인증의 보호 범위나 업무 원점에서 사용하는 신원이 섞일 수 있습니다.",
        "별도 handle의 route에서 Basic 인증, 두 자격 제거, 전용 단일 원점 또는 점검 없는 명시적 round_robin 풀과 검증된 ID의 header_up 한 개를 확인하세요.",
    ),
    "session_shadow": (
        "우선순위가 높은 분기가 다른 인증 정책 전체를 가려 해당 경로의 보호 여부를 확인할 수 없습니다.",
        "겹치는 경로의 실제 보호 범위를 확인하고 서로 다른 정책을 명시적으로 분리하세요.",
    ),
    "session_target": (
        "외부 인증 대상을 확정할 수 없거나 자격을 안전하게 보낼 수 없습니다.",
        "기존 신뢰 정책을 유지하세요. 검증한 HTTP 루프백 IPv4와 포트 하나만 지원합니다.",
    ),
    "session_uri": (
        "쿼리 교체나 동적 검증 경로는 인증 판단을 바꿀 수 있습니다.",
        "원래 쿼리를 유지하는 고정 절대 경로 하나를 uri로 지정할 수 있는지 확인하세요.",
    ),
    "session_copy": (
        "신원 매핑의 역할·중복·출처가 불분명합니다.",
        "copy_headers에는 Remote-User 또는 X-Authenticated-User 한 개와 선택적인 Remote-Groups 또는 X-Authenticated-Groups 한 개만 사용하세요. > 오른쪽은 같은 역할의 이름이어야 합니다.",
    ),
    "session_option": (
        "추가된 외부 인증 옵션이나 중복 선언으로 검증 방식이 달라집니다.",
        "uri 하나와 선택적인 copy_headers 한 줄 또는 블록만 지원합니다. 그 밖의 정책이 필요하면 기존 서비스를 유지하세요.",
    ),
    "session_strip": (
        "인증이 불가능해지거나 업무 원점에 자격이 전달될 수 있습니다.",
        "route에서 forward_auth 직후 request_header -Authorization과 request_header -Cookie를 각각 한 번 선언한 뒤 고정 reverse_proxy로 끝내세요.",
    ),
    "session_proxy": (
        "업무 원점이나 신원 필드의 최종 전달 상태를 확정할 수 없습니다.",
        "인증 서버와 겹치지 않는 고정 HTTP 원점 1~256개를 지정하고 주소 중복·DNS 별칭·헤더 편집을 확인하세요.",
    ),
    "balance": (
        "가용 원점 집합과 요청 분포를 보존할 수 없습니다.",
        "세션 분기에서 round_robin, random, first, least_conn 중 한 정책만 검증했습니다. 기존 분산 정책을 유지하고 선택 범위를 확인하세요.",
    ),
    "shared_least_conn": (
        "다른 풀과 주소를 공유하면 진행 중 요청 수를 세는 범위가 달라질 수 있습니다.",
        "least_conn의 모든 원점이 이 분기 전용인지 확인하세요. 공유가 필요하면 기존 구성을 유지하세요.",
    ),
    "passive": (
        "이 위치에서는 업무 실패 정책의 적용 대상을 확인할 수 없습니다.",
        "세션 전용 reverse_proxy 안의 단일 행 옵션만 지원합니다. 중첩과 인증 범위를 확인한 뒤 다시 검사하세요.",
    ),
    "passive_window_required": (
        "양수 fail_duration 없이는 업무 실패를 기록하지 않아 제외 규칙이 동작하지 않습니다.",
        "실패를 기억할 기간을 정하고 같은 블록에 예를 들어 fail_duration 2s를 명시한 뒤 다시 검사하세요.",
    ),
    "passive_duration": (
        "실패 기록 기간 또는 헤더 지연 기준이 0이거나 범위·정밀도를 보존할 수 없습니다.",
        "1~3600000ms의 정수로 표현되는 단일 ms·s·m·h 값을 사용하세요. 예를 들어 250ms로 검사하세요.",
    ),
    "passive_status": (
        "원점 상태 코드별 실패 기여 횟수를 확정할 수 없습니다.",
        "unhealthy_status 한 줄에 200~599 또는 2xx~5xx를 1~16개 지정하세요. 겹치면 각 항목이 집계됩니다.",
    ),
    "passive_threshold": (
        "업무 실패에 따른 원점 제외 횟수가 범위를 벗어났습니다.",
        "max_fails에 1~1024 정수 한 개를 지정한 뒤 다시 검사하세요.",
    ),
    "duplicate_passive_option": (
        "업무 실패 지시어가 중복되어 의도한 집계 조건을 확인할 수 없습니다.",
        "각 지시어를 한 번씩만 선언하세요. 상태 목록은 중복 기여를 확인하고 한 줄에 작성하세요.",
    ),
    "shared_passive": (
        "Caddy는 주소의 실패 횟수를 공유할 수 있지만 Kubio는 풀마다 별도로 셉니다.",
        "수동 정책이 있는 모든 원점 주소를 다른 분기와 분리해 다시 검사하세요. 공유가 필요하면 기존 구성을 유지하세요.",
    ),
    "capacity": (
        "과부하 시 대상 선택과 요청 거절 기준이 달라질 수 있습니다.",
        "기존 운영 정책을 보존하세요. Kubio의 대상별 허가와 대기열은 별도로 확인해야 합니다.",
    ),
    "retry": (
        "재시도 횟수와 본문 재전송 조건을 보존할 수 없습니다.",
        "명시적인 재시도 정책은 변환하지 않습니다. 기존 서비스를 유지하고 업무 중복 처리 위험을 확인하세요.",
    ),
    "session_public": (
        "공개 경로를 통한 인증 정보 전달이나 신원 위조 가능성을 배제할 수 없습니다.",
        "고정 respond를 사용하거나 보호 경로와 같은 원점의 공개 reverse_proxy에서 header_up으로 Authorization, Cookie, Remote-User, Remote-Groups, X-Authenticated-User, X-Authenticated-Groups를 각각 제거하세요.",
    ),
    "auth": (
        "계정이나 인증 범위가 달라질 수 있어 모든 보호 경로를 차단합니다.",
        "사이트마다 basic_auth 한 블록만 사용하세요. 외부 위임과 중첩 인증은 별도로 검증하세요.",
    ),
    "auth_tls": (
        "평문 경로는 Basic 자격을 보호할 수 없습니다. 고정 응답의 인증도 자동 이식하지 않습니다.",
        "수동 HTTPS와 고정 reverse_proxy, 인증 후 Authorization 제거를 확인하세요.",
    ),
    "auth_algorithm": (
        "알고리즘과 적용 경로가 확정되지 않아 로그인 정책을 보존할 수 없습니다.",
        "basic_auth에 매처를 붙이지 말고 bcrypt 또는 argon2id와 선택적 고정 realm을 사용하세요.",
    ),
    "auth_realm": (
        "인증 영역을 같은 401 챌린지에 안전하게 표시할 수 없습니다.",
        "realm은 ASCII 영숫자와 _.@+- 및 내부 공백으로 된 1~128자 고정 문자열인지 확인하세요.",
    ),
    "auth_count": (
        "계정 목록이 비었거나 검사 한도를 초과해 모든 계정을 보존할 수 없습니다.",
        "인증 블록당 1~256개, 변환 후 설정 전체 4,096개 이내인지 확인하세요.",
    ),
    "auth_account": (
        "계정 목록을 온전히 검증하지 못해 이 인증 정책 전체를 차단했습니다.",
        "각 줄에 고정 사용자명과 기존 해시가 하나씩 있는지 확인하세요. 일부 계정만 이식하지 않습니다.",
    ),
    "auth_name": (
        "사용자 이름을 Basic 인증과 전용 헤더에서 정확히 구별할 수 없습니다.",
        "사용자명은 대소문자가 구별되는 ASCII 영숫자와 _.@+-로 된 1~128자여야 합니다.",
    ),
    "auth_duplicate": (
        "같은 사용자명이 두 번 지정돼 사용할 자격이 불분명합니다.",
        "해당 계정의 올바른 기록을 확인하고 중복 정의를 해결하세요.",
    ),
    "auth_hash": (
        "선택한 알고리즘의 해시 형식이나 검증 비용을 지원하지 않습니다.",
        "기존 해시와 알고리즘을 확인하세요. bcrypt 2a·2b·2y 비용 04~14 또는 Argon2id v19의 지원 범위를 확인하세요.",
    ),
    "auth_strip": (
        "자격을 원점에 전달하거나 인증 전에 제거하면 보호된 요청의 동작이 달라집니다.",
        "고정 프록시를 사용하고 basic_auth 직후 request_header -Authorization을 명시하세요.",
    ),
    "auth_identity": (
        "검증한 ID를 보장할 수 없어 원점에서 요청자를 잘못 식별할 수 있습니다.",
        "인증된 reverse_proxy 안에서 header_up X-Authenticated-User {http.auth.user.id} 한 번만 사용하세요.",
    ),
    "auth_boundary": (
        "공개·보호 분기의 인증 경계나 원점의 사용자 ID 출처를 보장할 수 없습니다.",
        "고정 경로 handle과 마지막 handle을 분리하고 공개 프록시에서 header_up -Authorization과 header_up -X-Authenticated-User를 확인하세요.",
    ),
    "scope": (
        "실행 순서 또는 적용 범위를 첫 일치 규칙 하나로 표현할 수 없습니다.",
        "배타적 handle과 마지막 기본 분기로 명시하고 겹치는 요청과 불일치 요청을 대조하세요.",
    ),
    "match": (
        "요청이 다른 경로로 전달될 수 있습니다.",
        "정확 경로 또는 /prefix/*와 단일 AND 조건으로 표현 가능한지 검토하고 경계 요청을 확인하세요.",
    ),
    "listener": (
        "리스너를 합치면 요청 수신 범위가 달라집니다.",
        "스킴, 정확한 호스트, 포트, 동일한 IPv4 bind를 명시하고 리스너별로 분리하세요.",
    ),
    "expansion": (
        "외부 파일이나 환경 치환에 따라 적용 대상이 달라집니다. 확장하지 않았습니다.",
        "로컬에서 검토한 독립 파일로 준비하고 비밀값을 포함한 입력과 출력을 보호하세요.",
    ),
    "header": (
        "헤더 교체·삭제 순서나 인증 정보 전달이 달라질 수 있습니다.",
        "충돌 없는 고정 헤더 정책으로 분리하고 원점 수신과 반복 응답 헤더를 확인하세요.",
    ),
    "upstream": (
        "원점 선택, Host 또는 전송 보안을 그대로 유지할 수 없습니다.",
        "기존 서비스는 유지하고 고정 HTTP 원점과 명시적 Host 처리 범위를 대조하세요.",
    ),
    "mapping": (
        "매핑 값의 적용 범위가 모호하거나 불필요합니다.",
        "하나의 문서 루트, 하나의 인증서 쌍 또는 필요한 루프백 리스너에만 매핑하세요.",
    ),
    "unknown": (
        "검증하지 않은 구문입니다. 생략하면 요청 또는 운영 정책이 달라질 수 있습니다.",
        "기존 처리를 유지하고 해당 기능을 별도 서비스로 분리하거나 지원을 추가한 뒤 다시 분석하세요.",
    ),
    "syntax": (
        "입력 형식이나 인자 조합이 올바르지 않습니다.",
        "해당 위치의 블록, 인용부호, 인자 수와 값 형식을 확인하세요.",
    ),
    "unsupported_child": (
        "상위 블록이 차단되어 하위 정책을 적용할 수 없습니다.",
        "상위 진단을 해결한 뒤 하위 옵션을 다시 확인하세요.",
    ),
}


def new_report(path):
    return {
        "schema": "kubio.migrate.v1",
        "file": "".join(c if c.isprintable() else "?" for c in path.name),
        "matrix_sha256": INDEX["matrix_sha256"],
        "status": "ready",
        "validation": "not_run",
        "items": [],
        "sites": [],
        "probe_pools": [],
        "coverage": {"nodes": 0, "accounted": 0, "tokens": 0, "accounted_tokens": 0},
    }


def diagnostic(
    code, location, site="*", path="*", ids=(), decision="invalid", problem="syntax"
):
    reason, fix = PROBLEMS[problem]
    return {
        "location": location,
        "site": site,
        "path": path,
        "feature_ids": list(ids),
        "decision": decision,
        "code": code,
        "reason": reason,
        "remedy": fix,
        "targets": [],
        "verify": "inspect를 다시 실행하고 해당 사이트의 허용·거절 요청을 원점까지 대조하세요.",
    }


def input_error(path, code, line, column):
    report = new_report(path)
    report["status"] = "invalid"
    report["items"].append(
        diagnostic(
            code,
            {
                "line": line,
                "column": column,
                "end_line": line,
                "end_column": column,
                "start": 0,
                "end": 0,
            },
        )
    )
    report["items"][0]["remedy"] = "입력을 UTF-8로 저장하고 1 MiB 이하인지 확인하세요."
    return report


def label(path):
    # Paths never include query values. Avoid echoing high-entropy path components.
    if path == "*":
        return path
    if not re.fullmatch(r"/[A-Za-z0-9._*/~-]{0,127}", path):
        return "[path]"
    return re.sub(r"[^/]{24,}", "[segment]", path)


def status(items):
    states = {i["decision"] for i in items}
    return next((s for s in BLOCK if s in states), "ready")


class Trace:
    def __init__(self, path, nodes):
        self.report = new_report(path)
        self.entries = {}
        self.nodes = list(walk(nodes))
        self.site = "*"
        self.path = "*"
        self.context = {}
        self.order = {}

    def scope(self, node, path):
        self.path = label(path)
        for child in walk([node]):
            self.context[child.start] = (self.site, self.path)

    def note(
        self,
        node,
        ids=(),
        *,
        targets=(),
        settings=(),
        probe_option=None,
        decision="automatic",
        code="translated",
        reason=None,
        verify=None,
    ):
        if node.start in self.entries:
            return
        rules = [RULES[i] for i in ids]
        if any(row["scope"] is None for row in rules):
            raise ValueError("no conversion rule")
        site, path = self.context.get(node.start, (self.site, self.path))
        cases = sorted({c for r in rules for c in r["case_ids"]})
        self.entries[node.start] = {
            "location": node.location(),
            "site": site,
            "path": path,
            "feature_ids": list(ids),
            "decision": decision,
            "code": code,
            "reason": reason or " / ".join(r["scope"] for r in rules),
            "remedy": "",
            "targets": [*targets, *(setting["target"] for setting in settings)],
            "verify": verify
            or (
                "관련 요청 대조 " + ", ".join(cases)
                if cases
                else "선택한 경로와 기본 분기, 설정 교체 전후를 확인하세요."
            ),
        }
        if probe_option:
            self.entries[node.start]["probe_option"] = probe_option
            self.entries[node.start]["reason"] = RULES["P16"]["options"][probe_option]
        if settings:
            self.entries[node.start]["settings"] = settings

    def fail(
        self,
        node,
        problem="unknown",
        ids=(),
        *,
        code=None,
        decision="unsupported",
        at=None,
        probe_option=None,
    ):
        if node.start in self.entries and self.entries[node.start]["decision"] in BLOCK:
            return
        site, path = self.context.get(node.start, (self.site, self.path))
        loc = (at or node).location()
        self.entries[node.start] = diagnostic(
            code or problem, loc, site, path, ids, decision, problem
        )
        if probe_option:
            self.entries[node.start]["probe_option"] = probe_option

    def link(self, node, *targets):
        row = self.entries[node.start]
        if row["decision"] not in BLOCK:
            row["targets"].extend(t for t in targets if t not in row["targets"])

    def finish(self):
        report = self.report
        covered = 0
        for node in self.nodes:
            if node.start not in self.entries:
                self.fail(node, "unsupported_child")
            row = self.entries[node.start]
            count = len(node.tokens) + (2 if node.opening else 0)
            covered += count
            row["tokens"] = count
            report["items"].append(row)
        report["coverage"] = {
            "nodes": len(self.nodes),
            "accounted": len(self.entries),
            "tokens": sum(len(n.tokens) + (2 if n.opening else 0) for n in self.nodes),
            "accounted_tokens": covered,
        }
        report["status"] = status(report["items"])
        for site, order in self.order.items():
            rows = [i for i in report["items"] if i["site"] in ("*", site)]
            report["sites"].append(
                {"site": site, "status": status(rows), "order": order}
            )
        return report


def render_text(report):
    lines = [f"{report['file']}  {report['status']}  check={report['validation']}"]
    selected = report["selection"]
    lines.append(f"이식 판정 {selected['mode']}")
    for pool in report["probe_pools"]:
        policy = (
            f"  health_counting={POLICY}" if pool["pool"] in selected["pools"] else ""
        )
        lines.append(
            f"{pool['line']}:{pool['column']}  {pool['site']} {pool['path']}  {pool['pool']}  원점 {pool['targets']}개  제외 {pool['fails']}회  복귀 {pool['passes']}회{policy}"
        )
    lines.extend(selected["limits"])
    if report.get("validation_error"):
        lines.append(
            report["validation_error"]
            + "  로컬 참조 파일과 kubio check 검증 조건을 확인하세요."
        )
    for site in report["sites"]:
        lines.append(f"{site['site']}  {site['status']}  " + " → ".join(site["order"]))
    for i in report["items"]:
        loc = i["location"]
        ids = ",".join(i["feature_ids"]) or "unclassified"
        lines.append(
            f"{loc['line']}:{loc['column']}  {i['site']} {i['path']}  {ids}  {i['decision']} [{i['code']}] {i['reason']}"
        )
        if "expansion" in i:
            counts = i["expansion"]
            lines.append(
                f"  이름 있는 매처 {counts['matchers']}개, 분기 {counts['branches']}개 → 변환 경로 {counts['routes']}개, 계정 {counts['accounts']}개 → {counts['expanded_accounts']}개"
            )
        if "branch" in i:
            b = i["branch"]
            order = (
                "route 작성 순서"
                if b["order"] == "route"
                else "단일 경로 구체성, 동순위 작성 순서, 마지막 기본 처리"
            )
            tests = [i["path"]]
            if b["matcher_line"]:
                tests.append(f"매처 {b['matcher_line']}행")
            if b["method"]:
                tests.append(b["method"])
            if b["header"]:
                tests.append("고정 헤더 일치")
            if b["query"]:
                tests.append("고정 쿼리 일치")
            lines.append(
                f"  배타 그룹 {b['group']} 순위 {b['rank']} ({order})  "
                + " AND ".join(tests)
            )
            when = {
                "before_auth": "인증 전",
                "after_auth": "승인 후",
                "none": "변환 없음",
            }[b["transform"]]
            query = {"preserve": "유지", "replace": "교체", "clear": "삭제"}[
                b["query_action"]
            ]
            pool = b.get("pool")
            dest = pool["name"] if pool else b["origin"] or f"고정 응답 {b['status']}"
            lines.append(f"  {b['auth']}  {when} {b['path']}  쿼리 {query} → {dest}")
            if pool:
                source = (
                    "Caddy 2.11.9 기본값"
                    if pool["balance_source"] == "caddy_default"
                    else "명시값"
                )
                ties = "  동률 무작위" if pool["random_ties"] else ""
                health = (
                    f"{pool['health_path']} ({pool['health_counting']})"
                    if pool["health_path"]
                    else "없음"
                )
                lines.extend(
                    [
                        f"  {pool['line']}행  upstream.{dest}.targets = "
                        + ", ".join(pool["targets"]),
                        f"  balance = {pool['balance']} ({source}){ties}  능동 점검 {health}",
                        "  업무 실패 창 적용, 기존 즉시 제외 끔 (passive_health = false)  업무 재시도 없음 (retries = 0)"
                        if "window" in pool
                        else "  수동 제외 끔 (passive_health = false)  업무 재시도 없음 (retries = 0)",
                        "  원점당 128건, 대기열 없음. 주소 간 DNS 별칭과 원점별 실제 수신을 확인하세요.",
                    ]
                )
            if b["verify"]:
                source = "변환된" if b["transform"] == "before_auth" else "원래"
                lines.append(
                    f"  검증 GET {b['verify']}  X-Forwarded-Uri와 검증 쿼리는 {source} URI 기준"
                )
        if "account_index" in i:
            lines.append(f"  계정 {i['account_index']} (이름과 해시 비공개)")
        if "forward_auth" in i:
            policy = i["forward_auth"]
            fields = ", ".join(policy["inputs"])
            copies = ", ".join(f"{k} → {v}" for k, v in policy["copy_headers"].items())
            choice = policy["auth_input"] or "미선택"
            lines.append(f"  --auth-input {choice}  본문 없는 GET  {fields}")
            lines.append(
                f"  2xx 승인 후 Authorization·Cookie 제거  복사 {copies or '없음'}"
            )
            lines.extend("  " + limit for limit in policy["limits"])
        if "auth" in i:
            a = i["auth"]
            source = "명시값" if a["algorithm_source"] == "explicit" else "Caddy 기본값"
            realm = (
                "명시값"
                if a["realm_source"] == "explicit"
                else "Caddy 기본값 restricted"
            )
            credential = "제거" if a["authorization_removed"] else "제거 미확인"
            user = "X-Authenticated-User" if a["user_header"] else "사용 안 함"
            lines.append(
                f"  {a['algorithm']} ({source}), 계정 {a['account_count']}개, realm {realm}, Authorization {credential}, ID 전달 {user}"
            )
        if "probe_option" in i:
            lines.append(f"  {i['probe_option']} (명시값)")
        if "settings" in i:
            for setting in i["settings"]:
                source = {
                    "caddy_default": "Caddy 2.11.9 기본값",
                    "explicit": "명시값",
                    "policy": "사용자가 선택한 집계 정책",
                }[setting["source"]]
                if setting.get("emitted") is False:
                    source += ", Kubio 기본값과 같아 키 생략"
                lines.append(f"  → {setting['target']} = {setting['value']} ({source})")
        elif i["targets"]:
            lines.append("  → " + ", ".join(i["targets"]))
        if i["remedy"]:
            lines.append("  " + i["remedy"])
        lines.append("  " + i["verify"])
    return "\n".join(lines) + "\n"
