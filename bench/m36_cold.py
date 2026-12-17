"""Independent first-use follow-up on the original M36 transport fixtures.

Each block starts a new server for each arm, including the K/K controls.
Measurements retain negotiation, first response and echo separately.
"""

import argparse
import asyncio
import os
import tempfile
import time
from pathlib import Path
from statistics import median

import m36_contract as contract

PAIRS = ("KB", "KK", "BK", "BK", "KK", "KB") * 4
CAP = 9
METHOD = {
    "schema": "kubio.cold.1",
    "cap_s": CAP,
    "blocks": list(PAIRS),
    "preparation_s": 1,
    "trials_s": 7,
    "cleanup_s": 1,
    "reason": "original 4 WSS pairs slower, also 3/4 WS and first HTTP",
    "endpoints": ["first_http", "ws", "wss", "tls", "ready", "probe", "parallel"],
    "split": [
        "client start -> origin received",
        "received -> client headers",
        "client headers -> completion",
    ],
    "warning": "positive paired median beyond median absolute K/K delta and >=75% pairs slower",
}


def phases(t):
    by_path = {q["path"]: q for q in t["received"]}
    x = {}
    for kind, req in zip(("http", "tls", "ws", "wss"), t["sent"][:4], strict=True):
        origin = by_path[req["path"]]
        x[kind + "_to_origin"] = origin["at"] - req["start"]
        x[kind + "_headers"] = req["headers"] - origin["at"]
        x[kind + "_tail"] = req["end"] - req["headers"]
    x["start_http"] = t["sent"][0]["end"]
    return x


def evidence(t, roots):
    return {**contract.audit_trial(t, roots), **phases(t)}


def summarize(rows):
    by_kind = {}
    z = [t for t in rows if t[0] != "KK"]
    kk = [t for t in rows if t[0] == "KK"]
    for key in z[0][1]:
        diffs = [b[key] - k[key] for _, k, b in z]
        control = [b[key] - k[key] for _, k, b in kk]
        up = sum(d > 0 for d in diffs)
        by_kind[key] = {
            "diff_us": diffs,
            "median_us": median(diffs),
            "slower": up,
            "controls_us": control,
            "median_abs_control_us": median(map(abs, control)),
            "follow_up": up * 4 >= 3 * len(z)
            and median(diffs) > median(map(abs, control)),
        }
    return by_kind


async def controlled(folder, bins, result):
    for key in ("a", "b"):
        d = folder / key
        d.mkdir()
        contract.openssl(d)
    result["roots"] = {ca: contract.sha(folder / ca / "ca.pem") for ca in ("a", "b")}
    for i, pair in enumerate(PAIRS):
        for arm in pair:
            row = {"arm": arm, "binary": result["builds"][arm], "block": i}
            result["trials"].append(row)
            await contract.Trial(folder, bins[arm], row).run()
            contract.audit_trial(row, result["roots"])


def setup(anchor):
    return {
        **METHOD,
        "anchor": contract.sha(anchor),
        "script": contract.sha(Path(__file__)),
        "original": contract.sha(Path(__file__).with_name("m36_contract.py")),
    }


def verify(out):
    out = Path(out)
    anchor = out / "contract.plan.json"
    base = contract.read(anchor)
    spec = out / "cold.plan.json"
    assert setup(anchor) == contract.read(spec)
    assert base["sources"]["bench/m36_contract.py"] == setup(anchor)["original"]
    data = contract.read(out / "cold.json")
    assert data["seal"] == contract.sha(spec)
    assert data["complete"] and 0 < data["elapsed_s"] <= CAP
    assert data["builds"] == {a: base["builds"][a] for a in "KB"}
    trials = data["trials"]
    assert [t["arm"] for t in trials] == list("".join(PAIRS))
    pairs = []
    for i, pair in enumerate(PAIRS):
        block = trials[2 * i : 2 * i + 2]
        for t in block:
            assert t["block"] == i and t["binary"] == data["builds"][t["arm"]]
        if pair == "BK":
            block.reverse()
        pairs.append((pair, *(evidence(t, data["roots"]) for t in block)))
    rates = summarize(pairs)
    resume = sum(
        next(q["resumed"] for q in t["received"] if q["path"] == "/secure/ws")
        for t in trials
    )
    return {
        "pairs": len(pairs),
        "rates": rates,
        "wss_resumed": resume,
        "alerts": [k for k in METHOD["endpoints"] if rates[k]["follow_up"]],
    }


def markdown(summary):
    names = {
        "ready": "기동 → TCP 준비",
        "first_http": "준비 → 첫 HTTP 본문",
        "start_http": "기동 → 첫 HTTP 본문",
        "tls": "HTTPS 새 원점 연결",
        "probe": "기동 → 첫 점검 수신",
        "ws": "첫 WS 왕복",
        "wss": "첫 WSS 왕복",
        "wss_to_origin": "WSS 출발 → 원점 수신",
        "wss_headers": "WSS 원점 수신 → 101 수신",
        "wss_tail": "WSS 101 수신 → 에코 수신",
        "parallel": "동시 첫 사용 8건",
    }
    rows = [
        "보조 진단은 본계약에서 첫 WSS 왕복이 네 쌍 모두 길어진 뒤 같은 절차를 새 프로세스에서 반복했다. KB·KK·BK·BK·KK·KB 순서를 네 번 실행했다. 본계약과 합산하지 않았다. 16쌍 중 12쌍 이상에서 증가하고 B−K 중앙값이 K/K 8쌍의 절대 변동 중앙값보다 큰 경우를 추가 확인 대상으로 정했다. 단위는 µs다.",
        "",
        "| 구간 | B−K 중앙값 | 범위 | 증가 쌍 | K/K 절대 변동 중앙값 | 추가 확인 |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for key, title in names.items():
        row = summary["rates"][key]
        d = row["diff_us"]
        warning = "필요" if row["follow_up"] else "기준 미달"
        rows.append(
            f"| {title} | {row['median_us']:+.1f} | {min(d):+d}…{max(d):+d} | {row['slower']}/16 | {row['median_abs_control_us']:.1f} | {warning} |"
        )
    rows.extend(
        [
            "",
            f"첫 HTTPS 요청은 48회 모두 전체 협상으로 확인했다. 그 뒤 별도 TCP로 연결한 WSS는 {summary['wss_resumed']}/48회 TLS 세션을 재개했다. 구간은 같은 시험기에서 관찰한 시각으로 나눴다. 원점 수신까지에는 연결과 협상 및 스케줄링이 포함된다. 각 구간의 중앙값은 합산하지 않는다. 짧은 반복으로 장기 안정성이나 작은 지연 차이의 원인까지 확정할 수 없다.",
        ]
    )
    return "\n".join(rows) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not __debug__:
        parser.error("checks required")
    start = time.monotonic()
    path = args.output.resolve()
    spec = path.with_suffix(".plan.json")
    anchor = path.with_name("contract.plan.json")
    work = Path(os.environ["KUBIO_WORK"]).resolve()
    bins = {a: work / a / "target/release/kubio" for a in "KB"}
    base = contract.read(anchor)
    result = {
        "builds": {a: contract.sha(bins[a]) for a in bins},
        "complete": False,
        "trials": [],
    }
    assert result["builds"] == {a: base["builds"][a] for a in "KB"}
    assert base["sources"]["bench/m36_contract.py"] == setup(anchor)["original"]
    assert not path.exists()
    if args.dry_run:
        contract.write(spec, setup(anchor))
        print("M36 cold diagnostic", len(PAIRS) * 2, "processes, cap", CAP, "s")
        return
    assert contract.read(spec) == setup(anchor)
    result["seal"] = contract.sha(spec)
    try:
        with tempfile.TemporaryDirectory(dir=work) as d:
            asyncio.run(asyncio.wait_for(controlled(Path(d), bins, result), 7))
        result["complete"] = True
    finally:
        result["elapsed_s"] = time.monotonic() - start
        contract.write(path, result)
    print("cold alerts", verify(path.parent)["alerts"])


if __name__ == "__main__":
    main()
