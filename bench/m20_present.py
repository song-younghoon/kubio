"""Generate Kubio's M20 reports from the verified trial ledger, without dependencies."""

import argparse
import html
import json
import math
from pathlib import Path
from statistics import median

PRODUCT = {"K": "Kubio", "C": "Caddy", "N": "NGINX OSS", "T": "Traefik Proxy", "P": "Kubio PGO"}
BASE = "KCNT"
ARMS = BASE + "P"
CASES = {
    "H": "HTTP/1.1 · 1 KiB · 동시성 32",
    "F": "HTTP/1.1 · 1 KiB · 초당 12,000건 예약",
    "S": "HTTPS · HTTP/2 · 1 KiB · 1연결 × 32스트림",
    "W": "HTTP/1.1 · 1 KiB · 동시성 128",
    "M": "HTTPS · HTTP/2 · 1 KiB · 4연결 × 8스트림",
    "D": "HTTP/1.1 · 64 KiB · 동시성 32",
    "T": "HTTPS · HTTP/1.1 · 1 KiB · 동시성 32",
}
METRICS = (("rps", "성공 RPS ↑", 0), ("cpu", "CPU µs/성공 ↓", 2), ("p99", "p99 ms ↓", 3))
MISSING = "—"


def fmt(value, digits=0):
    return MISSING if value is None else f"{value:,.{digits}f}"


def pct(value):
    return MISSING if value is None else ("0.00%" if abs(value) < 0.005 else f"{value:+.2f}%")


def center(values):
    return median(values) if values else None


def span(values, digits=0):
    if not values:
        return MISSING
    mid = fmt(median(values), digits)
    return f"{mid} ({fmt(min(values), digits)}–{fmt(max(values), digits)})"


def diff(a, b):
    return 100 * (a / b - 1) if a is not None and b else None


def as_mb(kib):
    return None if kib is None else kib / 1024


def quality(row):
    """The fixed-rate loss budget includes unstarted work. Timeouts are a subset."""
    planned, started, ok, errors, missed, timeouts = (
        row[k] for k in ("planned", "started", "ok", "errors", "missed", "timeouts")
    )
    if (
        planned <= 0
        or started + missed != planned
        or ok + errors != started
        or min(ok, errors, missed, timeouts) < 0
        or timeouts > errors
    ):
        raise ValueError("inconsistent fixed-arrival counters")
    return row["p99"] is not None and row["p99"] <= 10 and 1000 * (errors + missed) <= planned


class Ledger:
    def __init__(self, data):
        self.data = data
        self.index = {}
        for row in data["samples"]:
            arm, case, block = row["arm"], row["case"], row["block"]
            key = (case, arm, block)
            expected_phase = "L3" if arm != "direct" and case in "HFS" else "L2"
            if (
                case not in CASES
                or arm not in (*PRODUCT, "direct")
                or row["phase"] != expected_phase
                or key in self.index
                or block < 1
                or (arm == "direct" and case not in "HWD")
            ):
                raise ValueError(f"unexpected or duplicate trial {key}")
            if row["valid"]:
                if (
                    row["ok"] <= 0
                    or any(not math.isfinite(row[k]) or row[k] < 0 for k, _, _ in METRICS)
                    or row["rps"] == 0
                ):
                    raise ValueError(f"invalid denominator or metric in trial {key}")
                if case == "F" and row["slo"] != quality(row):
                    raise ValueError(f"wrong fixed-rate classification {key}")
                if arm != "direct" and arm not in data["products"]:
                    raise ValueError(f"missing product {arm}")
            self.index[key] = row
        products = data["products"]
        if "K" in products and "P" in products and products["K"]["sha256"] == products["P"]["sha256"]:
            raise ValueError("general and PGO hashes coincide")

    def rows(self, case, arms=ARMS):
        selected = [r for (c, a, _), r in self.index.items() if c == case and a in arms and r["valid"]]
        return sorted(selected, key=lambda r: (r["block"], r["pos"]))

    def vals(self, case, arm, key):
        return [r[key] for r in self.rows(case, (arm,)) if r[key] is not None]

    def pairs(self, case, left, right):
        other = {r["block"]: r for r in self.rows(case, right)}
        return [(r, other[r["block"]]) for r in self.rows(case, left) if r["block"] in other]

    def changes(self, case, left, right, key):
        deltas = [diff(a[key], b[key]) for a, b in self.pairs(case, left, right)]
        return [d for d in deltas if d is not None]

    def complete(self, case, arms):
        return len(set.intersection(*({r["block"] for r in self.rows(case, a)} for a in arms)))

    def passed(self, arm):
        rows = self.rows("F", arm)
        return f"{sum(quality(r) for r in rows)}/{len(rows)}" if rows else MISSING


def escape(value):
    return html.escape(str(value))


def md_cell(value):
    return html.escape(str(value), quote=False).replace("|", r"\|").replace("\n", "<br>")


class Document:
    """Emit every caption, cell and conclusion once for both standalone formats."""

    def __init__(self, date):
        self.md, self.web = [], []
        style = Path(__file__).with_name("m20.css").read_text(encoding="utf-8")
        title = "Kubio M20 · 리버스 프록시 성능 결산"
        self.web.append(
            f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<title>{title}</title><style>{style}</style></head><body id="top"><main>
<header><div class="brand"><span aria-hidden="true">K</span> KUBIO &nbsp; / &nbsp; 20</div>
<nav aria-label="보고서 바로가기"><a href="#findings">판단</a><a href="#targets">목표</a>"""
            + "".join(f'<a href="#{c}" title="{t}">{c}</a>' for c, t in CASES.items())
            + '<a href="#direct">직결</a><a href="#source">근거</a></nav></header>'
        )
        self.md.append("# " + title)
        self.web.append(f"<h1>{title}</h1>")
        self.note(f"{date}  ·  로컬 단기 관측  /  일반 배포판 4종과 선택형 PGO 1종", "eyebrow")

    def heading(self, label, anchor=None):
        level = 2 if anchor else 3
        self.md.append("#" * level + " " + label)
        attr = f' id="{anchor}"' if anchor else ""
        self.web.append(f"<h{level}{attr}>{escape(label)}</h{level}>")

    def note(self, text, kind=""):
        self.md.append(("> " if kind == "limit" else "") + md_cell(text))
        self.web.append(f'<p class="{kind}">{escape(text)}</p>')

    def table(self, headers, rows, kind=""):
        def md_row(cells):
            return "| " + " | ".join(md_cell(v) for v in cells) + " |"

        out = [md_row(headers), md_row(["---", *(["---:"] * (len(headers) - 1))])]
        web = [f'<div class="scroll {kind}" tabindex="0"><table><thead><tr>']
        web.extend(f'<th scope="col">{escape(label)}</th>' for label in headers)
        web.append("</tr></thead><tbody>")
        for cells in rows:
            if len(headers) != len(cells):
                raise ValueError("inconsistent report columns")
            out.append(md_row(cells))
            web.append(f'<tr><th scope="row">{escape(cells[0])}</th>')
            web.extend(f"<td>{escape(v)}</td>" for v in cells[1:])
            web.append("</tr>")
        self.md.append("\n".join(out))
        self.web.append("".join(web) + "</tbody></table></div>")

    def details(self, text):
        self.md.append(f"<details><summary>{escape(text)}</summary>")
        self.web.append(f"<details><summary>{escape(text)}</summary>")

    def close(self):
        self.md.append("</details>")
        self.web.append("</details>")

    def charts(self, db, case):
        """Zero-based scales per condition and unit. Offset dots for repeated equal values."""
        self.web.append('<div class="charts">')
        for key, title, digits in METRICS:
            series = {a: db.vals(case, a, key) for a in ARMS}
            limit = max((v for group in series.values() for v in group), default=0)
            if limit <= 0:
                continue
            self.web.append(f"<figure><figcaption>{title}</figcaption>")
            for arm, values in series.items():
                if not values:
                    continue
                mid = median(values)
                self.web.append(
                    f'<div class="series {arm}"><span>{PRODUCT[arm]}</span><div class="track">'
                    f'<i style="width:{100 * mid / limit:.5f}%"></i>'
                )
                for row in db.rows(case, arm):
                    val = row[key]
                    if val is None:
                        continue
                    tip = f"{PRODUCT[arm]} · {row['block']}회 · {fmt(val, digits)}"
                    self.web.append(
                        f'<b title="{tip}" style="left:{100 * val / limit:.5f}%;'
                        f'top:{(row["block"] - 1) * 8 + 4}px"></b>'
                    )
                self.web.append(f"</div><strong>{fmt(mid, digits)}</strong></div>")
            self.web.append(
                f'<div class="scale"><span>0</span><span>{fmt(limit, digits)}</span></div></figure>'
            )
        self.web.append("</div>")

    def finish(self):
        links = ["summary.json", "samples.csv", "L1.json", "L2.json", "L3.json", "reproduce.md"]
        self.md.append(" · ".join(f"[{p}](results/m20/{p})" for p in links) + " · [이전 M19](M19.md)")
        self.web.append(
            "<footer>"
            + "".join(f'<a href="results/m20/{p}">{p}</a>' for p in links)
            + '<a href="M19.md">이전 M19</a><a href="#top">맨 위로 ↑</a></footer></main></body></html>'
        )
        return "\n\n".join(self.md) + "\n", "\n".join(self.web) + "\n"


def overview(doc, db):
    doc.heading("H · 일반 배포판 4종", "overview")
    doc.note(
        "HTTP/1.1 · 1 KiB · 동시성 32  /  H는 3회 측정의 중앙값, F는 초당 12,000건 예약 시 품질 통과 횟수",
        "muted",
    )
    doc.table(
        ["일반 배포판", *(label for _, label, _ in METRICS), "부하 PSS MiB ↓", "F 통과"],
        [
            [
                PRODUCT[a],
                *(fmt(center(db.vals("H", a, k)), d) for k, _, d in METRICS),
                fmt(as_mb(center(db.vals("H", a, "pss"))), 1),
                db.passed(a),
            ]
            for a in BASE
        ],
        "overview",
    )
    doc.web.append('<div class="spot">')
    doc.note("H · 선택형 PGO의 일반판 대비 변화 · 블록별 변화율 중앙값", "caption")
    doc.note(
        "   /   ".join(
            label + " " + pct(center(db.changes("H", "P", "K", k)))
            for k, label in (("rps", "RPS"), ("cpu", "CPU/성공"), ("p99", "p99"))
        ),
        "value",
    )
    doc.note(
        f"Kubio PGO의 H 중앙값은 {fmt(center(db.vals('H', 'P', 'rps')))} RPS, F 통과는 {db.passed('P')}회다."
    )
    doc.web.append("</div>")
    doc.note(db.data.get("limit", "단기 관측으로 최대 지속 처리량은 판정하지 않는다."), "limit")
    if any(not db.complete(case, BASE) for case in "HFS"):
        doc.note("일반 4종 결산은 부분 완료다. H·F·S 중 4종 모두를 함께 측정하지 못한 조건이 있다.", "limit")
    doc.heading("관측 결과와 다음 과제", "findings")
    paired = db.changes("H", "K", "N", "rps")
    needed = db.changes("H", "N", "K", "rps")
    if paired and needed:
        doc.note(
            f"H에서 일반판의 NGINX OSS 대비 처리량 차이는 {pct(median(paired))}다. "
            f"일반판을 분모로 계산한 동등 처리량까지의 추가 개선율은 {max(0, median(needed)):.2f}%다. "
            f"성공당 CPU 차이는 {pct(center(db.changes('H', 'K', 'N', 'cpu')))}, "
            f"p99 차이는 {pct(center(db.changes('H', 'K', 'N', 'p99')))}다. "
            "각 수치는 같은 블록에서 계산한 변화율의 중앙값이다."
        )
    for text in db.data.get("analysis", []):
        doc.note(text)
    doc.note(
        "H·F·S는 2초 예열 후 8초씩 최대 3블록, W·M·D·T는 1초 예열 후 2초씩 최대 2블록이다. "
        "화살표는 유리한 방향을, 괄호는 관측 최솟값과 최댓값을 뜻한다. — 는 미측정 또는 계산 불가다. "
        "빈 블록에 과거 수치를 채우지 않았다. 단기 관측으로 지속 수용량이나 통계적 유의성을 판단할 수 없다."
    )
    doc.heading("폐쇄형 부하에서 일반판의 처리량 차이")
    doc.note(
        "각 경쟁 제품을 분모로 삼은 블록별 RPS 변화율의 중앙값이다. 양수면 Kubio가 더 많은 요청을 처리했다. "
        "마지막 열은 Kubio를 분모로 삼아 NGINX OSS와 동등해질 때까지 필요한 개선율을 표시한다. "
        "고정 도착률 F는 별도로 품질과 비용을 평가했다."
    )
    rows = []
    for case in "HSWMDT":
        if not db.rows(case, "K"):
            continue
        needed = center(db.changes(case, "N", "K", "rps"))
        rows.append(
            [
                f"{case} · {CASES[case]}",
                *(pct(center(db.changes(case, "K", y, "rps"))) for y in "CNT"),
                MISSING if needed is None else f"{max(0, needed):.2f}%",
            ]
        )
    if rows:
        doc.table(["조건", "대 Caddy", "대 NGINX OSS", "대 Traefik Proxy", "NGINX OSS까지"], rows)


def targets(doc, db):
    doc.heading("12만·15만 RPS 도달 여부", "targets")
    rows = []
    for case in "HW":
        for arm in "KP":
            vals = db.vals(case, arm, "rps")
            if not vals:
                continue
            rows.append(
                [
                    f"{case} · {PRODUCT[arm]}",
                    fmt(median(vals)),
                    fmt(max(vals)),
                    *(f"{sum(v >= mark for v in vals)}/{len(vals)}" for mark in (120000, 150000)),
                    fmt(max(0, 150000 - median(vals))),
                    f"{max(0, diff(150000, median(vals))):.2f}%",
                ]
            )
    doc.table(
        ["동시성 H 32 / W 128", "중앙 RPS", "최고 RPS", "≥12만", "≥15만", "15만까지 RPS", "필요 개선율"], rows
    )
    doc.note(
        "도달 횟수는 반올림 전 값으로 판정했다. 필요 개선율의 분모는 해당 조건·빌드의 중앙값이다. "
        "선택형 빌드에는 ThinLTO와 코드 생성 설정, PGO의 효과가 함께 들어 있다."
    )
    doc.note(
        "이전 M19의 선택형 배포판은 3초씩 4블록에서 동시성 32일 때 123,185 RPS, 128일 때 121,421 RPS를 기록했다. "
        "이번 표와 도달 횟수는 M20에서 새로 측정한 시료로 계산했다.",
        "muted",
    )
    doc.heading("선택형 배포판과 일반판의 차이")
    doc.note(
        "각 값은 블록별 100 × (P/K − 1)의 중앙값이다. H·W의 P/N은 선택형 빌드와 일반 NGINX OSS의 참고 비교다."
    )
    for left, right, title, cases in (("P", "K", "P/K", CASES), ("P", "N", "P/N 참고", "HW")):
        doc.table(
            [title, "쌍", "RPS ↑", "CPU/성공 ↓", "p99 ↓", "부하 PSS ↓"],
            [
                [
                    c,
                    len(db.pairs(c, left, right)),
                    *(pct(center(db.changes(c, left, right, k))) for k in ("rps", "cpu", "p99", "pss")),
                ]
                for c in cases
            ],
        )
    doc.heading("S · HTTP/2 단일 연결에서 반복된 이상이 있는가")
    pairs = db.pairs("S", "P", "K")
    if pairs:
        rows, factors, rates, both = [], [], [], 0
        for p, k in pairs:
            delta = diff(p["rps"], k["rps"])
            factor = p["p99"] / k["p99"] if k["p99"] else None
            if factor is not None:
                factors.append(factor)
                both += int(delta <= -11.27 and factor >= 2.19)
            rates.append(delta)
            rows.append(
                [
                    p["block"],
                    fmt(k["rps"]),
                    fmt(p["rps"]),
                    pct(delta),
                    fmt(k["p99"], 3),
                    fmt(p["p99"], 3),
                    fmt(factor, 3),
                ]
            )
        doc.table(["블록", "K RPS", "P RPS", "P/K 변화", "K p99 ms", "P p99 ms", "P/K 배수"], rows)
        doc.note(
            f"최저 처리량 변화는 {pct(min(rates))}, 최대 p99 배수는 {fmt(max(factors) if factors else None, 3)}배다. "
            f"M19 마지막 S의 두 조건(−11.27% 이하, 2.19배 이상)이 함께 나타난 블록은 {both}/{len(factors)}개다."
        )
    else:
        doc.note("같은 블록에서 두 빌드를 모두 측정한 결과가 없다.")


def compare(doc, db, case):
    """Show paired changes irrespective of direction. Avoid an aggregate winner."""
    rows, others = [], {}
    for arm in "CNT":
        pairs = db.pairs(case, "K", arm)
        deltas = db.changes(case, "K", arm, "rps")
        mine = [k["rps"] for k, _ in pairs]
        theirs = [y["rps"] for _, y in pairs]
        flags = []
        if pairs:
            others[arm] = median(db.vals(case, arm, "rps"))
            if max(min(mine), min(theirs)) <= min(max(mine), max(theirs)):
                flags.append("RPS 범위 겹침")
            if min(deltas) < 0 < max(deltas):
                flags.append("RPS 방향 반전")
            p99 = db.changes(case, "K", arm, "p99")
            if p99 and min(p99) < 0 < max(p99):
                flags.append("p99 방향 반전")
            if any(r["errors"] + r["missed"] for pair in pairs for r in pair):
                flags.append("오류·누락")
            if case == "F" and any(not quality(r) for pair in pairs for r in pair):
                flags.append("품질 미달")
            if len(pairs) < (3 if case in "HFS" else 2):
                flags.append("블록 부족")
        rows.append(
            [
                PRODUCT[arm],
                len(pairs),
                *(pct(center(db.changes(case, "K", arm, key))) for key in ("rps", "cpu", "p99", "pss")),
                " / ".join(flags) or MISSING,
            ]
        )
    doc.table(["일반판의 비교 대상 Y", "쌍", "RPS ↑", "CPU/성공 ↓", "p99 ↓", "부하 PSS ↓", "주의"], rows)
    if case == "F":
        doc.note("고정 도착률에서는 RPS 순위를 매기지 않는다. 품질 기준을 충족한 시료끼리 비용을 비교한다.")
    elif others:
        best = max(others, key=others.get)
        ratio = median(db.vals(case, "K", "rps")) / others[best]
        band = "관측상 동등 이상" if ratio >= 1 else "관측상 근접" if ratio >= 0.95 else "근접 기준 미달"
        if (
            len(others) < 3
            or db.complete(case, BASE) < (3 if case in "HFS" else 2)
            or any(r["errors"] + r["missed"] for r in db.rows(case, BASE))
        ):
            band = "블록 부족 또는 오류로 판정 유보"
        doc.note(
            f"일반판 RPS 중앙값은 경쟁 제품 중 중앙값이 가장 높은 {PRODUCT[best]}의 "
            f"{ratio * 100:.2f}%다({band}). "
            "표의 블록별 변화율과 계산 방식이 다르다.",
            "muted",
        )
    ratio = db.data["headroom"].get(case)
    if ratio is not None and ratio < 2:
        doc.note(f"원점 직결 여유가 {ratio:.2f}배여서 이 조건의 최고 수용량 판정을 유보한다.")
    if case == "M":
        doc.note(
            "워커별 연결 분포에 따라 일반판과 NGINX의 처리량 순서가 바뀌었다. 관측 비율만으로 우열을 정하지 않는다."
        )
    if case != "F" and db.pairs(case, "K", "N"):
        gap = median(db.changes(case, "K", "N", "rps"))
        catch = max(0, median(db.changes(case, "N", "K", "rps")))
        doc.note(
            f"NGINX OSS를 분모로 본 일반판 처리량 변화는 {pct(gap)}, 일반판을 분모로 본 "
            f"동등 처리량까지의 추가 개선율은 {catch:.2f}%다. 블록별 변화율의 중앙값을 썼다."
        )
    doc.details("같은 블록의 변화율과 두 시료의 시작 시각 차이")
    doc.note(
        "각 행의 분모는 오른쪽 제품이다. 시간 차이는 왼쪽 시료의 시작 시각에서 오른쪽 시료의 시작 시각을 뺀 값이다."
    )
    rows = []
    comparisons = [("K", y) for y in "CNT"] + [("P", "K")]
    if case in "HW":
        comparisons.append(("P", "N"))
    for x, y in comparisons:
        label = f"{PRODUCT[x]} / {PRODUCT[y]}" + (" (참고)" if (x, y) == ("P", "N") else "")
        for a, b in db.pairs(case, x, y):
            rows.append(
                [
                    label,
                    a["block"],
                    f"{a['start_s'] - b['start_s']:+.2f}",
                    *(pct(diff(a[k], b[k])) for k in ("rps", "cpu", "p99", "pss")),
                ]
            )
    doc.table(["비교", "블록", "시간 차이 s", "RPS ↑", "CPU/성공 ↓", "p99 ↓", "부하 PSS ↓"], rows)
    doc.close()


def fixed_details(doc, db):
    doc.note(
        "예약 시각부터 본문 검증 완료까지 p99가 10 ms 이내이고 실패와 누락의 합이 예약의 0.1% 이하면 통과다. "
        "예약 = 시작 + 누락, 시작 = 성공 + 실패다. 타임아웃은 실패에 포함했다. "
        "마감 후 완료한 성공·실패 건수도 각각 성공·실패에 한 번씩만 포함했다."
    )
    passed = []
    for a in ARMS:
        rows = [r for r in db.rows("F", a) if quality(r)]
        if rows:
            passed.append(
                [
                    PRODUCT[a],
                    db.passed(a),
                    span([s["cpu"] for s in rows], 2),
                    span([s["p99"] for s in rows], 3),
                    span([as_mb(s["pss"]) for s in rows if s["pss"] is not None], 1),
                ]
            )
    if passed:
        doc.table(["통과 시료만 집계", "통과/측정", "CPU µs/성공 ↓", "p99 ms ↓", "부하 PSS MiB ↓"], passed)
    else:
        doc.note("이번 F에서는 품질 기준을 충족한 시료가 없었다.")
    doc.table(
        [
            "블록 · 제품",
            "예약",
            "시작",
            "성공",
            "실패",
            "누락",
            "타임아웃",
            "마감 후 성공/실패",
            "손실률",
            "p99 ms ↓",
            "판정",
        ],
        [
            [
                f"{r['block']} · {PRODUCT[r['arm']]}",
                *(fmt(r[k]) for k in ("planned", "started", "ok", "errors", "missed", "timeouts")),
                f"{fmt(r['after_window_ok'])}/{fmt(r['after_window_errors'])}",
                f"{100 * (r['errors'] + r['missed']) / r['planned']:.4f}%",
                fmt(r["p99"], 3),
                "통과" if quality(r) else "미달",
            ]
            for r in db.rows("F")
        ],
    )
    doc.details("예약 후 시작 지연과 요청 처리 시간")
    doc.note(
        "각 구간의 p99는 별도로 구했다. 두 구간의 p99를 더하면 전체 p99와 다를 수 있다. "
        "시작 후 처리 시간에는 전송과 응답 검증도 포함된다."
    )
    doc.table(
        ["블록 · 제품", "예약 → 시작 p99 ms", "시작 → 검증 p99 ms", "예약 → 검증 p99 ms"],
        [
            [
                f"{r['block']} · {PRODUCT[r['arm']]}",
                *(fmt(r.get(key), 3) for key in ("launch_p99", "service_p99", "p99")),
            ]
            for r in db.rows("F")
        ],
    )
    doc.close()


def raw_details(doc, db, case):
    rows = db.rows(case)
    labels = [f"{r['block']}.{r['pos']} · {PRODUCT[r['arm']]}" for r in rows]
    doc.details("시료별 처리량과 지연 시간")
    doc.note("블록.순서와 단계 시작 후 경과 초를 표시했다. 오류와 누락은 성공 수에서 제외했다.")
    doc.table(
        ["시료", "시작 s", "성공", "오류", "누락", "RPS ↑", "CPU µs/성공 ↓", "p50 ms", "p95 ms", "p99 ms ↓"],
        [
            [
                label,
                fmt(r["start_s"], 2),
                *(fmt(r[k]) for k in ("ok", "errors", "missed", "rps")),
                fmt(r["cpu"], 2),
                *(fmt(r[k], 3) for k in ("p50", "p95", "p99")),
            ]
            for label, r in zip(labels, rows)
        ],
    )
    if any(r["errors"] for r in rows):
        doc.note("HTTP 503은 상태 오류에, 타임아웃은 상태 또는 전송 오류에 포함된다.")
        doc.table(
            ["시료", "상태 오류", "HTTP 503", "응답 검증 실패", "전송 오류", "타임아웃"],
            [
                [
                    label,
                    *(
                        fmt(r.get(k))
                        for k in ("bad_status", "http_503", "invalid_response", "transport_errors", "timeouts")
                    ),
                ]
                for label, r in zip(labels, rows)
                if r["errors"]
            ],
        )
    doc.close()
    doc.details("시료별 자원과 원점 연결")
    doc.table(
        ["시료", "서버 코어", "원점 코어", "발생기 코어", "유휴 MiB", "부하 MiB", "FD", "클라이언트 연결"],
        [
            [
                label,
                *(fmt(r[k], 3) for k in ("server_cores", "origin_cores", "client_cores")),
                *(fmt(as_mb(r[k]), 2) for k in ("idle_pss", "pss")),
                fmt(r["fds"]),
                fmt(r["sockets"]),
            ]
            for label, r in zip(labels, rows)
        ],
    )
    doc.table(
        ["시료", "신규 TCP", "첫 요청", "요청 없이 종료", "재사용 요청", "재사용률 % ↑", "신규/1만 ↓"],
        [
            [
                label,
                *(fmt(r[k]) for k in ("new", "first", "unused", "reused")),
                fmt(r["reuse"], 5),
                fmt(r["new_per_10k"], 4),
            ]
            for label, r in zip(labels, rows)
        ],
    )
    doc.close()


def condition(doc, db, case):
    phase = "L3" if case in "HFS" else "L2"
    doc.heading(f"{case} · {CASES[case]}", case)
    if not db.rows(case):
        doc.note(f"{phase}에서 유효 시료를 확보하지 못했다.")
        return
    doc.note(
        f"{phase}  /  일반 4종 완전 블록 {db.complete(case, BASE)}개  /  P 포함 완전 블록 {db.complete(case, ARMS)}개",
        "eyebrow",
    )
    doc.charts(db, case)
    for arms, title in ((BASE, "일반 배포판"), ("P", "선택형 배포판")):
        rows = []
        for arm in arms:
            samples = db.rows(case, arm)
            if not samples:
                continue
            rows.append(
                [
                    PRODUCT[arm],
                    len(samples),
                    *(span(db.vals(case, arm, k), d) for k, _, d in METRICS),
                    *(fmt(sum(s[k] for s in samples)) for k in ("errors", "missed")),
                ]
            )
        if rows:
            doc.table([title, "회", *(label for _, label, _ in METRICS), "총 오류", "총 누락"], rows)
    if db.data.get("pooled"):
        doc.details("반복 전체의 지연 분포")
        doc.note(
            "같은 조건과 실행 파일에서 성공 요청의 지연 히스토그램을 버킷별로 더했다. "
            "요청이 많은 시료에 가중치가 더 실린다. 위 표는 각 시료에서 구한 백분위수의 중앙값과 범위다."
        )
        combined = []
        for a in ARMS:
            if item := db.data["pooled"].get(case + a):
                if item["ok"] != sum(db.vals(case, a, "ok")):
                    raise ValueError("pooled success count")
                combined.append(
                    [PRODUCT[a], fmt(item["ok"]), *(fmt(item[key], 3) for key in ("p50", "p95", "p99"))]
                )
        doc.table(["제품", "합산 성공", "p50 ms", "p95 ms", "p99 ms"], combined)
        doc.close()
    compare(doc, db, case)
    if case == "F":
        fixed_details(doc, db)
    if case == "D":
        doc.note("검증한 응답 본문 바이트로 유효 처리량과 GiB당 서버 CPU 시간을 계산했다.")
        doc.table(
            ["제품", "유효 MiB/s ↑", "CPU ms/GiB ↓"],
            [
                [PRODUCT[a], span(db.vals(case, a, "mib_s"), 2), span(db.vals(case, a, "cpu_ms_gib"), 2)]
                for a in ARMS
                if db.rows(case, a)
            ],
        )
    if case in "SM":
        doc.note(
            "연결당 최대 스트림은 부하 발생기가 관측한 동시 요청 수다. 네트워크 프레임 동시성은 미측정이다. "
            "NGINX OSS의 클라이언트 소켓 수는 워커 PID 순서다. 워커별 처리량과 CPU는 직결 진단 아래에 정리했다."
        )
        doc.table(
            ["블록 · 제품", "TLS 연결", "연결당 최대 스트림", "워커별 소켓", "원점 신규 TCP", "재사용률 % ↑"],
            [
                [
                    f"{r['block']} · {PRODUCT[r['arm']]}",
                    fmt(r["sockets"]),
                    fmt(r["streams"]),
                    " / ".join(map(str, r["nginx"])) or MISSING,
                    fmt(r["new"]),
                    fmt(r["reuse"], 5),
                ]
                for r in db.rows(case)
            ],
        )
    doc.heading("자원과 원점 연결")
    doc.table(
        ["제품", "유휴 PSS MiB", "부하 PSS MiB ↓", "FD", "신규 TCP", "신규/1만 ↓", "재사용률 % ↑"],
        [
            [
                PRODUCT[a],
                *(span([as_mb(v) for v in db.vals(case, a, key)], 1) for key in ("idle_pss", "pss")),
                span(db.vals(case, a, "fds"), 1),
                span(db.vals(case, a, "new"), 1),
                span(db.vals(case, a, "new_per_10k"), 3),
                span(db.vals(case, a, "reuse"), 4),
            ]
            for a in ARMS
            if db.rows(case, a)
        ],
    )
    raw_details(doc, db, case)


def diagnostics(doc, db):
    doc.heading("원점 직결과 측정 한계", "direct")
    headroom = db.data["headroom"]
    rows = []
    for c in "HWD":
        values = [r["rps"] for r in db.rows(c, ("direct",)) if not r["errors"] and not r["missed"]]
        rates = [r["rps"] for r in db.rows(c) if not r["errors"] and not r["missed"]]
        ratio = median(values) / max(rates) if values and rates else None
        if (ratio is None) != (headroom.get(c) is None) or (
            ratio is not None and not math.isclose(ratio, headroom.get(c) or 0, rel_tol=1e-6)
        ):
            raise ValueError(f"wrong headroom for {c}")
        rows.append(
            [
                c,
                span(values),
                span(db.vals(c, "direct", "origin_cores"), 2),
                span(db.vals(c, "direct", "client_cores"), 2),
                fmt(ratio, 3),
                MISSING if ratio is None else ("충족" if ratio >= 2 else "미달"),
            ]
        )
    doc.table(["조건", "직결 RPS", "원점 코어", "발생기 코어", "직결/프록시", "2배 목표"], rows)
    doc.note(
        "직결 여유는 같은 응답 크기·동시성에서 L2 직결 RPS 중앙값을 P 포함 최고 단일 프록시 RPS로 나눈 값이다. "
        "직결 여유가 2배에 미달하면 최고 용량 판정을 유보한다. "
        "이 비율 하나로 원점이나 발생기의 포화를 확정할 수 없다. H는 L3의 프록시와 비교한다."
    )
    direct = [r for r in db.data["samples"] if r["valid"] and r["arm"] == "direct"]
    if direct:
        doc.note(
            "직결 진단은 폐쇄형이다. 직결 경로의 본문 처리량과 CPU는 루프백 전송과 바이트 검증을 포함한다. "
            "고정 도착률 달성은 F의 예약·시작·검증 장부에서만 확인한다."
        )
        doc.table(
            ["조건 · 블록", "직결 RPS", "성공", "실패", "원점 코어", "발생기 코어", "MiB/s", "p99 ms"],
            [
                [
                    f"{r['case']} · {r['block']}",
                    fmt(r["rps"]),
                    fmt(r["ok"]),
                    fmt(r["errors"]),
                    fmt(r["origin_cores"], 3),
                    fmt(r["client_cores"], 3),
                    fmt(r["mib_s"], 2),
                    fmt(r["p99"], 3),
                ]
                for r in direct
            ],
        )
    doc.heading("제품별 측정 중 CPU 사용량")
    doc.note(
        "아래 값은 시료별 평균 코어 사용량의 중앙값과 범위다. 서버 관련 프로세스의 user와 system 시간을 합산했다."
    )
    doc.table(
        ["조건 · 제품", "서버 코어", "원점 코어", "발생기 코어"],
        [
            [
                f"{c} · {PRODUCT[a]}",
                *(span(db.vals(c, a, k), 2) for k in ("server_cores", "origin_cores", "client_cores")),
            ]
            for c in CASES
            for a in ARMS
            if db.rows(c, a)
        ],
    )
    if any("host_sibling_busy" in r for r in db.rows("H")):
        doc.heading("호스트 부하와 스케줄링")
        doc.note(
            "시료별 /proc/stat에서 서버 CPU 0·1과 그 SMT 형제 6·7의 전체 사용량을 각각 두 CPU에 걸쳐 합산했다. "
            "다른 프로세스와 인터럽트를 포함한다. 스로틀링은 세 역할의 cgroup 증가량을 합친 값이다."
        )
        rows = []
        for c in CASES:
            trials = db.rows(c)
            if trials:
                rows.append(
                    [
                        c,
                        span([t["host_product_busy"] for t in trials], 2),
                        span([t["host_sibling_busy"] for t in trials], 2),
                        fmt(sum(t["throttle_us"] for t in trials)),
                    ]
                )
        doc.table(["조건", "서버 CPU 사용 코어", "SMT 형제 사용 코어", "스로틀링 µs"], rows)
        doc.details("Kubio 스레드별 실행 시간과 실행 대기")
        doc.note(
            "시료 시작과 종료에 모두 관측된 tokio-rt-worker 스레드를 실행 시간 내림차순으로 나열했다. "
            "같은 이름의 blocking 스레드도 있다. OS 실행 대기는 태스크 또는 원점 풀 대기와 구분한다."
        )
        doc.table(
            ["조건 · 블록 · 빌드", "실행 ms", "실행 대기 ms"],
            [
                [
                    f"{c} · {t['block']} · {t['arm']}",
                    *(" / ".join(fmt(v, 1) for v in t[k]) for k in ("tokio_ms", "runqueue_ms")),
                ]
                for c in CASES
                for t in db.rows(c, "KP")
            ],
        )
        doc.close()
    doc.heading("NGINX OSS 워커별 분포")
    doc.note(
        "각 칸을 시료 내 워커 PID 오름차순으로 읽는다. 소유한 클라이언트 소켓별 성공 수를 워커마다 합산했다. "
        "코어 수는 schedstat 실행 시간을 측정 시간으로 나눈 값이다. 이 진단값은 서버 CPU에 다시 더하지 않았다."
    )
    rows = []
    for case in CASES:
        for r in db.rows(case, "N"):
            fields = []
            for key, digits in (("nginx", 0), ("nginx_ok", 0), ("nginx_rps", 1), ("nginx_cores", 3)):
                values = r.get(key) or []
                if values and len(values) != len(r["nginx"]):
                    raise ValueError(f"NGINX worker count mismatch for {case}")
                fields.append(" / ".join(fmt(v, digits) for v in values) or MISSING)
            rows.append([f"{case} · {r['block']}", *fields])
    if rows:
        doc.table(["조건 · 블록", "소켓", "성공", "성공 RPS", "코어"], rows)
    else:
        doc.note("NGINX OSS 유효 시료가 없다.")


def provenance(doc, db):
    data = db.data
    doc.heading("실행 환경과 재현 근거", "source")
    doc.table(
        ["단계", "실측 초", "예산 초"],
        [
            [level, fmt(data["elapsed"].get(level), 3), limit]
            for level, limit in (("L1", 30), ("L2", 180), ("L3", 600))
        ],
    )
    for text in data.get("environment", []):
        doc.note(text)
    if data.get("policy"):
        doc.heading("비교 구성")
        doc.table(["설정", "Kubio · PGO", "Caddy", "NGINX OSS", "Traefik Proxy"], data["policy"], "policy")
    doc.heading("실행 파일")
    doc.note("제품별 기능은 비교에 사용한 범위다. 전체 컴파일 정보는 단계 원본의 meta.products에 보관했다.")
    doc.note("파일 크기에는 기능 구성과 링크 방식이 영향을 준다. 메모리 사용량은 별도로 측정했다.")
    for arm in ARMS:
        product = data["products"].get(arm)
        if not product:
            doc.note(f"{PRODUCT[arm]} 미확보")
            continue
        entries = [["버전", product.get("version") or product.get("output", MISSING)]]
        entries.extend(
            [name, product[key]]
            for name, key in (
                ("플랫폼", "platform"),
                ("기능", "features"),
                ("경로", "path"),
                ("출처", "source"),
                ("SHA-256", "sha256"),
            )
            if key in product
        )
        doc.table([f"{arm} · {PRODUCT[arm]}", f"{fmt(product['bytes'])} bytes"], entries, "identity")
    excluded = [s for s in data["samples"] if not s["valid"]]
    if excluded:
        doc.heading("무효 시료")
        doc.table(
            ["조건", "제품", "블록", "사유"],
            [[s["case"], s["arm"], s["block"], s.get("reason", "단계 원본 참조")] for s in excluded],
        )
    doc.heading("원본과 오프라인 재생성")
    doc.note(
        "저장소 루트에서 첫 명령으로 단계별 원본을 검산하고, 두 번째 명령으로 두 보고서를 재생성한다. "
        "두 번째 명령에 --check를 추가하면 기존 보고서와 계산 결과를 대조한다. 두 명령 모두 부하를 발생시키지 않는다."
    )
    cmd = (
        "python3 -B bench/m20_audit.py --check\n"
        "python3 -B bench/m20_present.py bench/results/m20/summary.json --output bench"
    )
    doc.md.append(f"```sh\n{cmd}\n```")
    doc.web.append(f"<pre><code>{cmd}</code></pre>")


def render(data):
    db = Ledger(data)
    doc = Document(data.get("date", "M20"))
    overview(doc, db)
    targets(doc, db)
    doc.heading("조건별 관측값을 읽는 법", "reading")
    doc.note(
        "HTML 그래프는 각 단위별로 0부터 시작한다. 막대는 중앙값, 점은 개별 시료다. K는 Kubio 일반판, P는 선택형 PGO다. "
        "CPU와 지연은 낮을수록, 처리량은 높을수록 유리하다. 지연 표에는 각 시료의 성공 요청 히스토그램에서 "
        "구한 백분위수를 요약했다. 성공 RPS와 성공당 CPU에는 마감 후 진행 중인 요청을 처리한 시간도 포함했다."
    )
    doc.note(
        "일반판 비교표는 같은 블록에서 100 × (K/Y − 1)을 계산한 뒤 중앙값을 표시한다. "
        "최고 경쟁 제품 대비 중앙값 비율 95%와 100%는 근접과 동등의 실무 기준이다. "
        "범위 겹침, 방향 반전, 오류·누락 또는 자원 제약이 있으면 우열을 판단하지 않는다."
    )
    doc.note(
        "부하 PSS와 FD는 각 시료에서 관측한 최댓값이다. 원점 연결은 예열이 끝난 뒤 서버 측정 직전과 직후에 읽은 계수의 차이다. "
        "창 밖에서 열린 연결의 첫 요청이나 창을 넘긴 종료 때문에 신규·첫 요청·요청 없는 종료가 일치하지 않을 수 있다. "
        "신규/1만은 신규 TCP 연결 수 × 10,000 / 성공 수다."
    )
    for case in CASES:
        condition(doc, db, case)
    diagnostics(doc, db)
    provenance(doc, db)
    return doc.finish()


def verify(data, md_text, html_text):
    """Recompute every value, including chart points. Reject stale manual edits."""
    for name, saved, expected in zip(("M20.md", "M20.html"), (md_text, html_text), render(data)):
        if saved != expected:
            raise ValueError(f"{name} differs from regenerated report")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary", type=Path)
    parser.add_argument("--output", type=Path, default=Path("bench"))
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    data = json.loads(args.summary.read_text(encoding="utf-8"))
    paths = [args.output / name for name in ("M20.md", "M20.html")]
    if not args.check:
        args.output.mkdir(parents=True, exist_ok=True)
        for path, report in zip(paths, render(data)):
            path.write_text(report, encoding="utf-8")
    verify(data, *(p.read_text(encoding="utf-8") for p in paths))
    print("M20 reports verified")


if __name__ == "__main__":
    main()
