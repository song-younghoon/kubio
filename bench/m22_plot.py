"""Render per-request scatter and a complete late-event breakdown without a browser."""

import gzip
import json
import math
import sys
from pathlib import Path
from xml.sax.saxutils import escape

from m22_report import LIMIT, ledger, report


def render(folder):
    panels = []
    for stage in ("split", "final"):
        report(folder / (stage + ".json"), panels)
    raw = json.loads((folder / "detail.json").read_bytes())
    for i, row in enumerate(raw["rows"], 1):
        arm = row["job"]["arm"]
        data = (folder / f"detail-{arm}.bin.gz").read_bytes()
        m = row["metrics"]
        panels.append(
            (
                "detail",
                i,
                {**row["job"], "missed": m["missed"], "p99": m["p99_ms"]},
                ledger(gzip.decompress(data), m),
            )
        )
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1240" height="2010" viewBox="0 0 1240 2010" role="img" aria-labelledby="title desc">',
        '<title id="title">Kubio M22 · 예약 지연과 출발 후 지연</title>',
        '<desc id="desc">최종 B와 X 비교에서 같은 요청의 지연을 산점도로 표시하고 고정 부하 구간별 10ms 초과 원인을 분류했다.</desc>',
        '<style>text{font-family:"Noto Sans CJK KR","Malgun Gothic",sans-serif;font-variant-numeric:tabular-nums}</style>',
        '<rect width="1240" height="2010" fill="#f3f6fa"/>',
    ]

    def text(x, y, v, size=15, color="#18364a", weight=400, anchor="start"):
        parts.append(
            f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}" font-weight="{weight}" text-anchor="{anchor}">{escape(str(v))}</text>'
        )

    def rect(x, y, w, h, c, rx=0):
        parts.append(
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{c}"/>'
        )

    def line(x, y, x2, y2, c):
        parts.append(f'<path d="M{x} {y} L{x2} {y2}" stroke="{c}"/>')

    def late_counts(rows):
        return [
            sum(
                e > LIMIT and (int(d > LIMIT) * 2 + int(r > LIMIT)) == key
                for e, d, r, _ in rows
            )
            for key in (2, 1, 3, 0)
        ]

    text(
        42,
        44,
        "KUBIO    /    M22      •      HTTP/1.1      /      12,000 RPS",
        16,
        "#086969",
        700,
    )
    text(42, 94, "느린 요청은 어디에서 기다렸나", 34, weight=700)
    text(
        42,
        130,
        "최종 주 비교 각 구간에서 전체 지연 E가 가장 긴 성공 요청 1%를 표시했다. 점 하나가 요청 한 건이다.",
        18,
    )
    text(
        42,
        163,
        "가로 D   예약 → 요청 시작        세로 R   요청 시작 → 본문 검증 완료        단위 ms",
        16,
    )
    text(42, 194, "●   E ≤ 10 ms", 16, "#087d83", 700)
    text(198, 194, "●   E > 10 ms", 16, "#c33a24", 700)
    text(
        361,
        194,
        "점선은 D + R = 10 ms 경계다. R에는 발생기와 통신, 프록시, 원점이 모두 포함된다.",
        15,
    )
    clouds = []
    for arm in "BX":
        cloud = []
        for stage, _, s, rows in panels:
            if stage == "final" and s["group"] == "main" and s["arm"] == arm:
                cloud += sorted(rows, key=lambda v: (-v[0], v[3]))[
                    : math.ceil(len(rows) / 100)
                ]
        clouds.append(cloud)
    span = max(
        15, 5 * math.ceil(max(max(d, r) for c in clouds for _, d, r, _ in c) / 5e6)
    )
    for ix, (arm, cloud) in enumerate(zip("BX", clouds, strict=True)):
        x = 40 + ix * 592
        rect(x, 216, 568, 442, "#ffffff", 14)
        text(
            x + 24,
            256,
            arm + ("   M21 일반판" if ix == 0 else "   M22 일반판"),
            22,
            weight=700,
        )
        text(
            x + 543,
            256,
            f"{len(cloud):,}건 중 {sum(late_counts(cloud))}건 초과",
            17,
            "#b53e24",
            700,
            "end",
        )

        def xy(d, r, x=x):
            return round(x + 65 + d * 462 / span, 2), round(604 - r * 306 / span, 2)

        for tick in range(0, span + 1, 5):
            a, b = xy(tick, tick)
            line(a, 298, a, 604, "#dae5eb")
            line(x + 65, b, x + 527, b, "#dae5eb")
            text(a, 627, tick, 13, anchor="middle")
            text(x + 51, b + 4, tick, 13, anchor="end")
        text(x + 31, 292, "R", 15, weight=700)
        text(x + 543, 627, "D", 15, weight=700)
        x1, y1 = xy(0, 10)
        x2, y2 = xy(10, 0)
        parts.append(
            f'<path d="M{x1} {y1}L{x2} {y2}" stroke="#7d6356" stroke-dasharray="5 5" stroke-width="2"/>'
        )
        for e, d, r, _ in sorted(cloud):
            a, b = xy(d / 1e6, r / 1e6)
            color, opacity, rad = (
                ("#087d83", 0.28, 2.2) if e <= LIMIT else ("#d54025", 0.78, 3)
            )
            parts.append(
                f'<circle cx="{a}" cy="{b}" r="{rad}" fill="{color}" opacity="{opacity}"/>'
            )
    text(42, 715, "10ms 초과 요청 분류", 25, weight=700)
    text(
        42,
        750,
        "각 구간의 성공 전체를 분류했다. D와 R이 모두 10ms 이하인 경우는 ‘합만’에, 출발하지 못한 예약은 ‘누락’에 표시했다.",
        16,
    )
    rect(40, 776, 1160, 45, "#163844", 6)
    cols = [494, 598, 706, 811, 916, 1023, 1150]
    text(60, 805, "실험  /  구간  /  제품", 16, "white", 700)
    for xx, h in zip(
        cols,
        ["E p99 (ms)", "누락", "D만", "R만", "둘 다", "합만", "초과 합계"],
        strict=True,
    ):
        text(xx, 805, h, 15, "#ffffff", 700, "end")
    names = {
        "origin": "원점 직결",
        "main": "주 비교",
        "repeat": "동일 B",
        "collect": "지표 수집",
        "physical": "발생기 2 CPU",
        "overhead": "원장 켬",
        "detail": "상세 진단",
    }
    for idx, (stage, i, s, rows) in enumerate(panels):
        y = 821 + idx * 31
        rect(40, y, 1160, 31, "#ffffff" if idx % 2 == 0 else "#eaf0f6")
        group = {"split": "분리", "final": "최종", "detail": "추적"}[stage]
        label = "—" if s["arm"] == "direct" else s["arm"]
        text(60, y + 22, f"{group} {i:02}     {label}      {names[s['group']]}", 15)
        n = late_counts(rows)
        for xx, value in zip(
            cols, [f"{s['p99']:.3f}", s["missed"], *n, sum(n)], strict=True
        ):
            text(
                xx,
                y + 22,
                value,
                15,
                "#b63c22" if xx == cols[-1] and value else "#18364a",
                700 if xx == cols[-1] else 400,
                "end",
            )
    text(
        42,
        1925,
        "1초 예열 · 3초 측정 · 구간당 36,000건 예약 · 한 호스트에서 측정",
        16,
        weight=700,
    )
    text(
        42,
        1955,
        "원장을 끈 비용 대조 2구간과 L1은 제외했다. 상세 진단은 별도 빌드이며 성능 점수에 포함하지 않는다.",
        15,
    )
    text(
        42,
        1983,
        "자료   bench/results/m22/    ·    split.json, final.json, detail.json, *.bin.gz",
        14,
        "#526877",
    )
    return "\n".join([*parts, "</svg>", ""])


if __name__ == "__main__":
    sys.stdout.write(render(Path(sys.argv[1])))
