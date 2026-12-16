"""Build and check the reference index bundled with kubio-migrate."""

import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MATRIX = ROOT / "docs/m22-matrix.json"
ADAPTER = ROOT / "bench/results/m22/adapter.json"
DEST = ROOT / "scripts/migrate/rules.json"

# This is an explicit allowlist, not a derivation from the M22 test result.
SCOPES = {
    "S01": "명시적 HTTP 또는 HTTPS 호스트 한 개와 포트. 같은 스킴과 리스너 공유",
    "S04": "사이트마다 IPv4 bind 한 개, 주소와 포트를 그대로 유지",
    "R01": "기본 정렬에서 redir 우선. 단일 경로 handle은 구체 경로 우선, 같은 매처는 작성 순서",
    "R02": "route 내부 작성 순서. 모든 경로에 최종 동작 필요",
    "R03": "handle 하나만 실행. 구체 경로와 마지막 fallback",
    "R04": "handle_path /prefix/* 하위 경로만 선택 후 접두사 제거",
    "M02": "안전한 ASCII 절대 경로 정확 일치",
    "M03": "완전한 세그먼트 뒤 /*, 루트 이외",
    "M04": "경로의 ASCII 대소문자만 무시",
    "M06": "단일 대문자 메서드 일치",
    "M07": "헤더 이름 하나와 고정값 일치",
    "M08": "쿼리 키 하나와 고정값 일치",
    "M09": "이름 붙인 블록의 AND 조건, 중복과 중첩 없음",
    "M22": "조건 없는 마지막 분기",
    "U01": "로컬 경로로 307 또는 308 이동, 선택적 ?{query}",
    "U03": "프록시 전 고정 경로. 세션 정책의 명시 순서에서 인증 전 또는 후, 쿼리 유지·교체·삭제",
    "U04": "보호 경로의 /prefix/*와 정확히 같은 접두사만 승인 후 uri strip_prefix로 제거",
    "H01": "인증 직후 Authorization 제거, 외부 인증 시 Cookie도 제거. 원점에 고정 요청 헤더 설정",
    "H02": "원점 요청 헤더 교체·삭제와 검증된 사용자·그룹 전달",
    "H03": "원점 응답 헤더 교체 또는 삭제",
    "H04": "Set-Cookie 각각 별도 값 추가",
    "H06": "고정 본문 또는 상태 응답",
    "H09": "파일에서 발생한 404 본문만 교체, 프록시 404 유지",
    "H15": "Link 각각 별도 값 추가",
    "F01": "Caddyfile 디렉터리 기준 명시적 문서 루트 또는 단일 --root 매핑",
    "F02": "기본 file_server, 파일과 디렉터리 인덱스 확인",
    "F04": "try_files {path}와 고정 SPA 파일 하나",
    "F05": "직접 파일 선택에서 슬래시 308과 Location. 이동 본문은 다를 수 있음",
    "E01": "zstd gzip 조합, 압축 해제 본문과 Vary 확인",
    "E02": "zstd gzip 조합, 압축 해제 본문과 Vary 확인",
    "A01": "수동 TLS에서 단일 Argon2id와 인증 후 Authorization 제거",
    "A02": "수동 TLS에서 bcrypt·복수 계정·고정 realm과 선택한 사용자 ID 치환",
    "A03": "수동 TLS 단일 사이트의 배타적 분기. 인증 시점 URI와 명시한 세션 입력을 검증 GET에 보내고 2xx 승인 후 사용자·그룹 매핑과 자격 제거",
    "P01": "주소와 포트가 고정된 HTTP 원점",
    "P02": "Host를 접속 대상 주소와 포트로 설정",
    "P03": "HTTP/1 원점에 수신 Host 보존",
    "P06": "가용 원점을 round_robin으로 순환. 시작 위치에 차이가 있을 수 있음",
    "P07": "세션의 전용 풀에서 진행 중 요청이 가장 적은 가용 원점. 동률일 때 무작위 선택",
    "P08": "세션 풀의 가용 원점 간 균등 무작위 선택. lb_policy 생략 시 Caddy 기본값 random 명시",
    "P11": "세션 풀의 목록 순서상 첫 가용 원점 선택",
    "P15": "고정 HTTP 경로에 기본 GET·2xx로 점검. 완료 후 간격을 적용하며 Caddy의 주기적 중첩 점검과 시점 차이 가능",
    "P16": "health_uri가 있는 고정 HTTP 원점의 점검 시한·메서드·상태·정적 헤더. 임계값 2 이상은 Caddy 2.11.9 횟수 집계를 명시해야 지원",
    "P17": "세션 업무 풀은 fail_duration 생략 시 수동 제외를 끕니다. 명시하면 전용 원점별로 각 실패를 기록하고 기간이 지날 때마다 하나씩 지웁니다.",
    "P19": "세션 사이트의 명명된 업무 풀에서 추가 업무 재시도 0회",
    "T11": "명시적 h2c 단일 원점과 원점 Host 지정",
    "T12": "WebSocket 교체 유예가 명시적 전역 grace_period와 같을 때만 공통 유예 사용",
    "L01": "수동 체인과 키 경로 한 쌍",
    "L13": "명시적 h1 h2. HTTP/3 비활성",
    "L17": "HTTP 전용 또는 수동 TLS. HTTPS 전용 입력은 추가 루프백 HTTP 이동 리스너 필요",
    "O11": "관리 HTTP API와 자동 저장은 이식하지 않음. 로컬 Unix 소켓과 원본 TOML 사용",
    "O13": "정수 초 단위의 종료 유예를 세대 교체에도 적용",
}


# Nested profiles document M25 and M26 evidence without changing M22's 169 IDs,
# historical verdicts, adapter references or service contract denominator.
PROBE_SCOPES = {
    "health_timeout": "점검 시작부터 최종 헤더까지 시한을 적용하며 별도 연결 제한은 유지합니다.",
    "health_passes": "생략 시 성공 1회에 복귀합니다. 2회 이상은 명시한 집계 정책으로 제외 이후의 점검 성공을 누적합니다.",
    "health_fails": "생략 시 점검 실패 1회에 제외합니다. 2회 이상은 명시한 집계 정책으로 가용 상태에서의 점검 실패를 누적합니다.",
    "health_method": "본문 없는 GET·HEAD만 점검에 사용합니다. 일반 요청 메서드는 그대로 전달합니다.",
    "health_status": "최종 200~599 또는 2xx~5xx를 판정합니다. 3xx도 이동 대상을 따라가지 않습니다.",
    "health_headers": "점검 전용의 허용된 정적 헤더만 이름별 한 값씩 전송합니다. 보고서에서는 값을 숨깁니다.",
}


def generate(matrix, adapter):
    features = matrix["features"]
    ids = {row["id"] for row in features}
    if len(features) != 169 or len(ids) != len(features) or not SCOPES.keys() <= ids:
        raise ValueError("missing or duplicate feature")
    if len(adapter["cases"]) != 72 or len(matrix["case_outcomes"]) != 46:
        raise ValueError("reference denominator")
    rules = {}
    for row in features:
        for key, known in (
            ("case_ids", matrix["case_outcomes"]),
            ("adapter_ids", adapter["cases"]),
        ):
            if not set(row[key]) <= known.keys() or len(set(row[key])) != len(row[key]):
                raise ValueError("broken reference " + row["id"])
        rules[row["id"]] = {
            k: row[k]
            for k in ("after", "meaning", "adapter_ids", "case_ids", "difference")
        } | {"scope": SCOPES.get(row["id"])}
    rules["P16"]["options"] = PROBE_SCOPES
    rules["P17"]["options"] = {
        "fail_duration": "업무 전송 실패는 성공 응답과 정상 점검을 거쳐도 남습니다. 원점의 503은 지정한 상태나 지연 조건에 맞을 때만 셉니다. Kubio는 동일한 평문 풀을 재로드할 때 남은 기간을 인계합니다. Caddy의 핸들러 교체 시점과 다를 수 있습니다.",
        "max_fails": "유효 실패가 임계값 이상이면 다음 요청부터 제외합니다. 생략 시 1회입니다.",
        "unhealthy_status": "원점의 최종 HTTP 상태와 일치하는 항목마다 한 번씩 셉니다. 중복과 계열 중첩을 보존합니다.",
        "unhealthy_latency": "업무 전송 시작부터 응답 헤더까지 지정 시간 이상이면 상태 기여와 별도로 한 번 셉니다. 인증·대기열·응답 본문은 제외합니다.",
    }
    return rules


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--write", action="store_true")
    args = cli.parse_args()
    raw = MATRIX.read_bytes()
    table = generate(json.loads(raw), json.loads(ADAPTER.read_bytes()))
    index = {
        "schema": "kubio.migrate.rules.v1",
        "matrix_sha256": hashlib.sha256(raw).hexdigest(),
        "rules": table,
    }
    result = json.dumps(index, ensure_ascii=False, indent=2) + "\n"
    if args.write:
        DEST.write_text(result)
    if DEST.read_text() != result:
        raise SystemExit("rule drift")
    print(f"{len(table)} features, {len(SCOPES)} scoped rules, references checked")
