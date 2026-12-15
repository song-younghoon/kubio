"""Rebuild the offline SVG from a Kubio M21 rehearsal ledger, without starting any process."""

import argparse
import itertools
import json
from collections import defaultdict
from html import escape
from pathlib import Path

LABELS = (
    ("O1-down", "O1 중단"),
    ("reload-refused", "잘못된 설정 거부"),
    ("reload-B", "B 적용"),
    ("O2-down", "O2 중단"),
    ("O1-back", "O1 다시 기동"),
    ("O2-back", "O2 다시 기동"),
    ("rollback-A", "A 복구"),
    ("drain", "종료 신호"),
    ("exit", "프로세스 종료"),
)
BIN_US = 25000
LEFT, RIGHT = 160, 1240
INK = "#122b42"
GRID = "#e0e6eb"
GREEN = "#08775d"
RED = "#bd3d2c"
PURPLE = "#6354ab"


def render(data):
    out = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1300 780" width="1300" height="780">',
        "<title>Kubio M21 장애 복구와 설정 교체</title>",
        "<style>text{font-family:system-ui,sans-serif;font-variant-numeric:tabular-nums}</style>",
        '<rect width="100%" height="100%" fill="white"/>',
    ]

    def text(x, y, value, size=14, fill=INK, anchor="start", bold=False):
        weight = 700 if bold else 400
        out.append(
            f'<text x="{x:.2f}" y="{y}" font-size="{size}" font-weight="{weight}" fill="{fill}" '
            f'text-anchor="{anchor}">{escape(str(value))}</text>'
        )

    def block(x1, x2, y, height, color, label=""):
        title = f"<title>{escape(label)}</title>" if label else ""
        out.append(
            f'<rect x="{x1:.2f}" width="{x2 - x1:.2f}" y="{y:.2f}" height="{height:.2f}" fill="{color}">{title}</rect>'
        )

    def line(x1, x2, y1, y2, color=GRID):
        out.append(f'<path d="M{x1:.2f} {y1} L{x2:.2f} {y2}" stroke="{color}"/>')

    events = {e["name"]: e["at_us"] for e in data["events"]}
    end = events["exit"]

    def axis(at):
        return LEFT + (RIGHT - LEFT) * at / end

    text(42, 47, "Kubio   /   장애 감지부터 정상 종료까지", 26, bold=True)
    text(
        1240,
        46,
        f"M21     ·     PID  {data['pid']}     ·     HTTP/1.1     ·     {end / 1e6:.3f} s",
        16,
        anchor="end",
    )
    text(42, 79, "단일 프로세스에서 두 서비스를 동시에 확인했다. 시간은 리허설 시작 후 경과 시간이다.", 15)
    text(1240, 79, "S   O1 + O2          T   O3", 15, anchor="end", bold=True)
    for n in range(0, end, 250000):
        line(axis(n), axis(n), 137, 530)
        text(axis(n), 553, f"{n / 1e6:g}", 12, anchor="middle")
    text(42, 553, "경과 시간 (초)")
    block(axis(events["S-excluded"]), axis(events["O1-back"]), 137, 393, "#fcf2ee")
    for name, y in (("S", 198), ("T", 269)):
        text(42, y - 29, f"{name} 성공률", 15, bold=True)
        text(42, y - 7, "0 – 100%", 12)
        line(LEFT, RIGHT, y, y)
        line(LEFT, RIGHT, y - 50, y - 50)
        buckets = defaultdict(list)
        for r in data["clients"]:
            if r["service"] == name and r["kind"] == "get":
                buckets[r["end_us"] // BIN_US].append(r["status"] == 200)
        for k, values in sorted(buckets.items()):
            num = sum(values)
            rate = num / len(values)
            height = max(3, 50 * rate)
            block(
                axis(k * BIN_US),
                axis((k + 1) * BIN_US),
                y - height,
                height,
                GREEN if rate == 1 else RED,
                f"{name} {k * BIN_US / 1000:g} ms  {num}/{len(values)}",
            )
    samples = [s for s in data["samples"] if "targets" in s["status"]]
    for n, label in enumerate(("O1", "O2", "O3", "설정 세대")):
        y = 294 + n * 31
        text(42, y + 15, label, 15, bold=True)
        for s, next_s in itertools.pairwise(samples):
            status = s["status"]
            if n < 3:
                ok = (status["targets"][0] + status["targets"][1])[n]
                color = GREEN if ok else RED
                tip = "가용" if ok else "제외"
            else:
                index = status["generation"] - 1
                color = (INK, PURPLE, "#266b9c")[index]
                tip = ("A₁", "B₂", "A₃")[index]
            block(axis(s["end_us"]), axis(next_s["end_us"]), y, 21, color, label + "  " + tip)
    for label, key in (("A · 1", "healthy"), ("B · 2", "S-excluded"), ("A · 3", "one-left")):
        text(axis(events[key]) + 4, 402, label, 13, "white", bold=True)
    text(42, 460, "활성 요청", 15, bold=True)
    peak = max(1, max(r["status"]["active_requests"] for r in samples))
    text(42, 483, f"0 – {peak}건", 12)
    for k in range(peak + 1):
        y = 530 - 95 * k / peak
        line(LEFT, RIGHT, y, y)
        text(148, y + 4, k, 12, anchor="end")
    coords = [
        f"{axis(r['end_us']):.2f},{530 - 95 * r['status']['active_requests'] / peak:.2f}" for r in samples
    ]
    out.append(f'<polyline fill="none" stroke="{PURPLE}" stroke-width="2" points="{" ".join(coords)}"/>')
    for i, (key, label) in enumerate(LABELS):
        x = axis(events[key])
        y = 107 + (i % 2) * 20
        line(x, x, 137, 530, "#556677")
        col = 45 + (i // 3) * 420
        row = 602 + (i % 3) * 34
        for cx, cy in ((x, y), (col + 9, row - 5)):
            out.append(f'<circle cx="{cx:.2f}" cy="{cy}" r="10" fill="{INK}"/>')
            text(cx, cy + 4, i + 1, 12, "white", "middle", True)
        text(col + 33, row, f"{events[key] / 1e6:.3f} s")
        text(col + 130, row, label, 15, bold=True)
    line(42, 1240, 695, 695)
    text(
        42,
        722,
        "성공률은 25 ms 동안 완료된 일반 GET 중 200 응답의 비율이다. 빨간색은 실패를 포함한 구간, 빈칸은 완료 표본이 없는 구간이다.",
    )
    text(
        42,
        748,
        "원점은 초록이 가용, 빨강이 제외 상태다. 상태는 다음 관측까지 표시했다. 활성 요청 수에는 SSE도 포함하며 관측 사이의 변화는 알 수 없다.",
    )
    out.append("</svg>")
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    print(render(json.loads(args.source.read_text())), end="")
