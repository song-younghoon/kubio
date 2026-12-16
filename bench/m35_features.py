"""Verify the product case inventory and render it without changing the M22 matrix."""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "bench/results/m35"
DOC = ROOT / "bench/M35-features.md"
GROUPS = {
    "I": "설치·첫 실행",
    "W": "정적 웹",
    "R": "라우팅·프록시",
    "A": "인증·격리",
    "B": "가용성",
    "T": "연결·전송",
    "C": "인증서",
    "O": "운영·복구",
    "X": "이식 도구",
}
KNOWN = ["지원", "제한 지원", "미지원", "미확정"]
TYPES = ["이번 실서버 확인", "이번 단위 확인", "과거 실측", "코드·문서 확인", "미검증"]
INTEGRATED = {"W01", "A04", "A05", "A07", "B05", "C01", "O03", "O04"}
FIRST = "bench/results/m35/first-3/first.json"
SERVICE = "bench/results/m35/service.json"
UNIT = "bench/results/m35/verification.txt"


def read_inventory():
    cases = json.loads((DATA / "features.json").read_text())
    assert cases["schema"] == "kubio.m35.cases.v1"
    return cases["rows"]


def validate(rows):
    legacy = json.loads((ROOT / "docs/m22-matrix.json").read_text())
    features = {f["id"]: f for f in legacy["features"]}
    historical = legacy["case_outcomes"]
    assert len(features) == legacy["feature_count"] == 169
    assert len(historical) == legacy["case_count"] == 46
    counts = Counter()
    titles = set()
    related = set()
    service = json.loads((ROOT / SERVICE).read_text())
    service_plan = json.loads((ROOT / SERVICE).with_suffix(".plan.json").read_text())
    expected = set(service_plan["expected"])
    visited = set()
    assert (
        "failure" not in service and not service["exit"] and not service["secret_hits"]
    )
    assert service["binary"] == service_plan["binary"]
    assert (
        service["binary"]
        == json.loads((ROOT / FIRST).with_suffix(".plan.json").read_text())[
            "release_sha256"
        ]["K"]
    )
    for case in rows:
        key = case["id"]
        area = case["area"]
        counts[area] += 1
        assert area == GROUPS[key[0]] and key == f"{key[0]}{counts[area]:02d}"
        assert case["case"] not in titles
        titles.add(case["case"])
        assert case["priority"] in ("P0", "P1", "P2")
        assert case["server"] in KNOWN and case["freshness"] in TYPES
        assert case["migration"] in {"지원", "해당 없음", "명시 선택", "차단", "조건부"}
        for field in ("case", "limit", "impact"):
            assert (
                case[field].strip()
                and "|" not in case[field]
                and "\n" not in case[field]
            )
        for ref in case["m22_ids"]:
            old = features[ref]
            assert set(old["case_ids"]) <= historical.keys()
            related.update(old["case_ids"])
        evidence = case["evidence"]
        assert evidence
        assert bool(case["service_contracts"]) == (SERVICE in evidence)
        assert set(case["service_contracts"]) <= expected
        visited.update(case["service_contracts"])
        for rel in evidence:
            assert (ROOT / rel).resolve().is_relative_to(ROOT)
            assert (ROOT / rel).is_file(), (key, rel)
        if case["freshness"] == TYPES[0]:
            assert evidence[0] == (SERVICE if key in INTEGRATED else FIRST)
            assert case["server"] in KNOWN[:2]
        elif case["freshness"] == TYPES[1]:
            assert evidence[0] == UNIT and any(
                f.startswith(("src/", "tests/")) for f in evidence
            )
        elif case["freshness"] == TYPES[2]:
            assert any(
                f.startswith(("bench/M", "bench/results/m")) and "35" not in f
                for f in evidence
            )
        elif case["freshness"] == TYPES[4]:
            assert case["server"] == "미확정"
    assert set(counts) == set(GROUPS.values())
    assert len(titles) == 67
    assert {r["id"] for r in rows if SERVICE == r["evidence"][0]} == INTEGRATED
    assert visited == expected
    return {
        "rows": len(rows),
        "areas": len(counts),
        "support": dict(Counter(r["server"] for r in rows)),
        "freshness": dict(Counter(r["freshness"] for r in rows)),
        "m22_linked_cases": len(related),
    }


def render(rows):
    lines = [
        "# M35 · 서비스별 도입 조건",
        "",
        "[종합 판정](M35.md) · [기계 판독 원장](results/m35/features.json) · [운영 절차](../docs/operations.md) · [설정 이식 범위](../docs/migrate-cli.md)",
        "",
        "표의 한 행은 운영자가 수행할 한 가지 작업이다. 제품 열은 네이티브 구성의 지원 범위이며 이식 도구 절에서는 해당 작업의 지원 범위다. 이식 열의 ‘조건부’는 검증한 구문과 배치만, ‘명시 선택’은 인증 입력이나 점검 횟수 정책 등을 사용자가 지정한 경우만 허용한다. ‘해당 없음’은 별도 운영 절차 또는 런타임 동작이다. 차단된 구성의 정책을 생략해 이식하지 않는다.",
        "",
        "확인 시점은 사례에 붙는다. 이번 실서버 확인에는 첫 실행과 개별 회귀, 통합 주문 서비스가 포함된다. 단위 확인에는 서버 내부 규칙과 이식기 오프라인 시험이 들어간다. 과거 실측은 원래의 환경과 입력에 한정된다. 이식 열은 별도 언급이 없으면 현재 [지원 문서](../docs/migrate-cli.md)와 [변환 규칙](../scripts/migrate/rules.json)을 따른다. P0은 도입 전 반드시 확인할 경계, P1은 적용 서비스가 필요한지 검토할 항목이다.",
        "",
        "마지막 열은 [M22의 169개 기능](../docs/m22-matrix.md)과 연결되는 ID다. 같은 ID의 일부만 적용되거나 이후 변경된 항목도 있다. 당시 [46개 계약](../docs/m22-matrix.json)의 결과를 이번 실행 수에 더하지 않았다. 한 시험으로 여러 사례를 확인하므로 행 수를 통과율로 해석할 수 없다.",
        "",
        "## 처음 실행하며 확인한 조건",
        "",
        "- [README](../README.md#첫-실행)의 설치 절차에서 빌드에는 Rust 1.100.1, C 컴파일러와 CMake가 필요했다. 스모크 시험은 Python 3, 직접 요청은 curl을 쓴다. 첫 HTTP 사이트 자체는 일반판 또는 HTTP/3 제외판 하나, TOML 한 개와 정적 HTML 한 개로 실행했다. 기동 전 검사와 기동은 `check`와 `run` 두 명령이다. 전체 예에서는 실행 중인 프로세스에 `status`, `reload`, `metrics`, `stop` 네 명령을 보냈다.",
        "- [첫 시험](results/m35/first.json)에서 검사기가 설정의 절대 경로를 표시했는데 시험 도구가 상대 경로를 기대했다. [다음 시험](results/m35/first-2/first.json)에서는 HTTP 두 판이 모두 성공했고 로컬 HTTPS 예제의 8080 포트가 점유돼 중단했다. 예제와 운영 서비스를 건드리지 않고 Bubblewrap으로 별도 네트워크를 만들어 [재검증](results/m35/first-3/first.json)했다. 일반 사용자는 충돌하는 예제 포트와 요청 주소를 함께 바꿀 수 있다.",
        "- [첫 HTTPS](../docs/tls.md#로컬-시작)는 실행 파일 한 개와 TOML 한 개를 사용한다. 서버가 쓸 수 있는 상태 디렉터리와 두 포트가 필요하다. 리디렉트와 HTTP 예외, 발급한 로컬 루트로 검증한 HTTPS 응답을 확인했다. OS 신뢰 저장소는 그대로 유지했다.",
        "- [기능 회귀](m35_first.py) 중 `tests/core.py`는 두 기능 구성에서 Cargo가 통합 시험용으로 만든 디버그판을 실행했다. 첫 실행의 직접 명령과 TLS·HTTP/3·프록시·gRPC·파일·재로드 개별 시험은 release를 썼다. 여섯 개별 시험은 분리된 서비스에서 병행했다.",
        "- [통합 서비스](results/m35/service.json)에서 같은 일반판·설정에 함께 둔 기능은 근거 열에 [계약명](results/m35/service.plan.json)을 적었다. 계약명은 사례의 일부와 연결되며 별도 판정은 [검산기](../examples/m35/replay.py)로 확인한다.",
    ]
    for area in GROUPS.values():
        lines.extend(
            [
                "",
                f"## {area}",
                "",
                "| 사례 | 제품 | 이식 | 확인 시점과 근거 | 적용 제한 | 사용자 영향·조치 | M22 |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        for r in rows:
            if r["area"] != area:
                continue
            evidence = " ".join(f"[{Path(p).name}](../{p})" for p in r["evidence"])
            if r["service_contracts"]:
                evidence += " · " + ", ".join(r["service_contracts"])
            refs = ", ".join(r["m22_ids"]) or "—"
            lines.append(
                f"| {r['id']} {r['priority']} · {r['case']} | {r['server']} | {r['migration']} | {r['freshness']} · {evidence} | {r['limit']} | {r['impact']} | {refs} |"
            )
    return "\n".join(lines) + "\n"


def audit():
    rows = read_inventory()
    summary = validate(rows)
    assert json.loads((ROOT / FIRST).read_text())["ok"]
    assert DOC.read_text() == render(rows)
    return summary


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--check", action="store_true")
    args = p.parse_args()
    if not __debug__:
        sys.exit("assertions required")
    if not args.check:
        DOC.write_text(render(read_inventory()))
    print(json.dumps(audit(), ensure_ascii=False))


if __name__ == "__main__":
    main()
