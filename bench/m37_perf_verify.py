"""M37 offline CPU, origin, request timing, PSS and policy accounting."""

import argparse
import gzip
import json
import re
import tomllib
from copy import deepcopy
from pathlib import Path
from statistics import median

from experiment import digest
from m8_report import require
from m11_cpu import _placement
from m20 import fingerprint
from m22_report import ledger
from m35_score import compare_blocks, delta, score_one
from m36_perf_verify import METRICS, csv_rows, memory, read
from m37_perf import HERE, INPUTS, plan


def spec_check(m):
    prev = read(HERE / "results/m36/perf.plan.json")["meta"]
    env = m["env"]
    require(
        env["inputs"] == {name: digest(HERE / name) for name in INPUTS}, "source drift"
    )
    require(env["versions"]["rust"].startswith("rustc 1.100.1 "), "compiler")
    paths = {arm: f"$WORK/{arm[0]}/target/release/kubio" for arm in ("K", "N0", "N1")}
    paths.update(
        driver="$WORK/m22load",
        xff="$WORK/m37load",
        rust="$WORK/origin20-target/release/rust-origin",
    )
    e = env["executable"]
    require(m["paths"] == paths and e.keys() == paths.keys(), "executable paths")
    require(
        all(
            item["bytes"] > 0 and re.fullmatch("[a-f0-9]{64}", item["sha256"])
            for item in e.values()
        ),
        "invalid identity",
    )
    hashes = {name: item["sha256"] for name, item in e.items()}
    require(
        e["N0"] == e["N1"]
        and len(set(hashes.values())) == 5
        and e["K"] == prev["env"]["executable"]["K"],
        "K or N binary",
    )
    k, n = m["builds"]["K"], m["builds"]["N"]
    require(
        k == prev["builds"]["K"]
        and n["source"] == "$WORK/N"
        and n["inputs"] != k["inputs"]
        and all(n[key] == k[key] for key in ("release_flags", "features", "access_log"))
        and all(
            n["inputs"][key] == k["inputs"][key]
            for key in ("Cargo.toml", "Cargo.lock", "rust-toolchain.toml")
        ),
        "release inputs",
    )
    layout = m["layout"]
    require(
        {name: layout[name] for name in ("product", "origin", "client")}
        == _placement(set(layout["allowed"]), layout["siblings"]),
        "physical cores",
    )
    t = m["templates"]
    require(t["K"] == t["N0"] == prev["templates"]["K"], "M36 template")
    enabled = tomllib.loads(t["N1"]["kubio.toml"])
    site = enabled["site"][0]
    route = site["route"][0]
    require(
        site.pop("client_ip")
        == {"trusted_proxies": ["127.0.0.1/32"], "require_proxy": True}
        and site.pop("rate_limit")
        == {
            "probe": {
                "requests": 1000000,
                "period_ms": 1000,
                "burst": 4096,
                "max_clients": 32,
            }
        }
        and route.pop("allow_cidrs") == ["192.0.2.42/32"]
        and route.pop("rate_limit") == "probe"
        and enabled == tomllib.loads(t["N0"]["kubio.toml"]),
        "N1 policy drift",
    )
    return hashes


def verify_order(rows):
    expected = [("repeat", case, 1, pos, "K") for case in "FW" for pos in (1, 2)]
    expected.extend(
        ("main", case, i // 2 + 1, i % 2 + 1, "K" if a == "K" else "N0")
        for case in "FWH"
        for i, a in enumerate("KNNKNKKN")
    )
    expected.extend(
        ("feature", "H", i // 2 + 1, i % 2 + 1, "N" + a) for i, a in enumerate("0110")
    )
    require(
        [
            tuple(r["job"][key] for key in ("group", "case", "block", "pos", "arm"))
            for r in rows
        ]
        == expected,
        "window order",
    )


def feature_receipt(r):
    """The controlled request was sent once before warm-up. No status read while scoring."""
    on = r["job"]["arm"] == "N1"
    first = r["origin_events"]["initial"]["stats"]
    after = r["origin_events"]["after"]["stats"]
    total = 1 + r["metrics"]["ok"] + r["warmup"]["ok"]
    expected = "192.0.2.42" if on else "127.0.0.1"
    require(
        first["calls"] == 1
        and first["uri"] == "/api?parity"
        and first["method"] == "GET"
        and first["parity"] == after["parity"]
        and first["parity"]["x-forwarded-for"] == expected
        and after["calls"] == total
        and not any(r[phase]["errors"] for phase in ("metrics", "warmup")),
        "feature origin receipt",
    )
    count = None
    if on:
        (p,) = r["policy"]
        (limit,) = p["limits"]
        count = limit["allowed"]
        require(
            p["forwarded"] == count == total
            and limit["name"] == "probe"
            and limit["entries"] == 1
            and limit["max_clients"] == 32
            and all(
                p[k] == 0
                for k in ("direct", "invalid", "oversize", "proxy_denied", "acl_denied")
            )
            and all(limit[k] == 0 for k in ("limited", "saturated", "reclaimed")),
            "policy debits",
        )
    else:
        require(r["policy"] == [], "unexpected active policy")
    return {"xff": expected, "calls": total, "debits": count}


def summarize(samples, case, feature=False):
    group = "feature" if feature else "main"
    chosen = [s for s in samples if s["group"] == group and s["case"] == case]
    arms = ("N0", "N1") if feature else ("K", "N0")
    inputs = {a: [r for r in chosen if r["arm"] == a] for a in arms}
    left, right = inputs.values()
    require(
        [r["block"] for r in left]
        == [r["block"] for r in right]
        == ([1, 2] if feature else [1, 2, 3, 4]),
        "incomplete pairs",
    )
    if feature:
        pairs = [delta(a, b) for a, b in zip(left, right, strict=True)]
        result = {
            "pairs": pairs,
            "median_pct": {key: median(p[key] for p in pairs) for key in pairs[0]},
        }
    else:
        result = compare_blocks(left, right, case)
        result["exceedances"]["pss"] = sum(p["pss"] > 5 for p in result["pairs"])
        if result["exceedances"]["pss"] >= 3:
            result["alerts"].append("pss_review")
        if case in "FW":
            result["KK"] = delta(
                *(s for s in samples if s["group"] == "repeat" and s["case"] == case)
            )
    result["arms"] = {
        a: {
            key: median(r[key] for r in series)
            if all(r[key] is not None for r in series)
            else None
            for key in METRICS
        }
        for a, series in inputs.items()
    }
    return result


def tamper(root, d):
    refused = []

    def reject(name, check):
        try:
            check()
        except (AssertionError, KeyError, TypeError, ValueError):
            refused.append(name)
            return
        raise ValueError("accepted " + name)

    rows = d["rows"]
    reject("order", lambda: verify_order(rows[::-1]))
    m = deepcopy(d["meta"])
    m["env"]["executable"]["N1"]["sha256"] = "0" * 64
    reject("changed N1", lambda: spec_check(m))
    r = deepcopy(rows[0])
    raw = gzip.decompress((root / "perf-01.bin.gz").read_bytes())
    reject("truncated F", lambda: ledger(raw[:-32], r["metrics"]))
    reject(
        "hidden reservation",
        lambda: ledger(raw, dict(r["metrics"], missed=r["metrics"]["missed"] + 1)),
    )
    r["resources"]["servers"][0]["cpu_s"] *= 1.1
    reject("CPU", lambda: score_one(r, d["meta"], d["cfg"], root, 1))
    r["score_anchor"]["pss"] += 2
    reject("PSS", lambda: memory(r))
    n = deepcopy(rows[-2])
    n["policy"][0]["limits"][0]["allowed"] -= 1
    reject("debits", lambda: feature_receipt(n))
    n = deepcopy(rows[-2])
    n["origin_events"]["initial"]["stats"]["parity"]["x-forwarded-for"] = "127.0.0.1"
    reject("XFF", lambda: feature_receipt(n))
    return refused


def verify(root, save=False):
    root = Path(root)
    d = read(root / "perf.json")
    seal = read(root / "perf.plan.json")
    require(
        set(seal) == {"meta", "cfg", "schema"}
        and all(d[k] == v for k, v in seal.items())
        and d["schema"] == "m37-perf/1"
        and d["complete"]
        and d["cfg"] == plan(),
        "sealed inputs",
    )
    meta = d["meta"]
    hashes = spec_check(meta)
    rows = d["rows"]
    verify_order(rows)
    require([r["job"] for r in rows] == d["cfg"]["jobs"], "job drift")
    prev = 0
    seen = set()
    samples = []
    errors = []
    holds = []
    for i, r in enumerate(rows, 1):
        require(
            r["digest"] == fingerprint({k: v for k, v in r.items() if k != "digest"}),
            "raw digest",
        )
        require(prev <= r["start_s"] and r["elapsed_s"] >= 4, "window overlap")
        prev = r["start_s"] + r["elapsed_s"]
        identity = r["first"]["pid"], r["first"]["start"]
        require(identity not in seen, "recycled server")
        seen.add(identity)
        feature = r["job"]["group"] == "feature"
        placement = (
            meta
            if not feature
            else {**meta, "paths": dict(meta["paths"], driver=meta["paths"]["xff"])}
        )
        s = score_one(r, placement, d["cfg"], root, i)
        s.update(m35_pss=s["pss"], **memory(r))
        if feature:
            s["receipt"] = feature_receipt(r)
        samples.append(s)
        if r["other_copies"] or r["copies_at_exit"] != 1:
            holds.append(f"{i} shared executable")
        if s["errors"] or r["warmup"]["errors"]:
            errors.append(f"{i} response error")
        if s["slo"] is False:
            holds.append(f"{i} F absolute limit")
    require(prev <= d["elapsed_s"] <= d["cfg"]["budget"], "elapsed")
    groups = {case: summarize(samples, case) for case in "FWH"}
    for case, g in groups.items():
        for key in g["alerts"]:
            (errors if key in ("rps", "cpu") else holds).append(f"{case} {key}")
    path = root / "samples.csv"
    body = csv_rows(samples)
    if save and not path.exists():
        with path.open("x") as dst:
            dst.write(body)
    require(path.read_text() == body, "inconsistent CSV")
    return {
        "samples": samples,
        "groups": groups,
        "feature": summarize(samples, "H", True),
        "errors": errors,
        "holds": holds,
        "elapsed_s": d["elapsed_s"],
        "sha256": hashes,
        "mutations": tamper(root, d),
    }


def markdown(d):
    samples = d["samples"]
    groups = d["groups"]
    lines = [
        "## 일반판 기본 경로와 전단 정책 사용 비용",
        "",
        "M34 일반판 K와 M37 후보 N을 비교했다. N0은 기존 설정, N1은 신뢰 전단·허용 목록·속도 제한을 켠 같은 바이너리다. HTTP/1.1 1 KiB 응답을 유지 연결로 받았다. 제품은 물리 코어 두 개, 원점 허가 128개, 유휴 상한 32개, 대기·재시도 0, 접근 로그 끔으로 고정했다. F는 32연결에서 초당 12,000건을 예약했다. W와 H는 각각 128·32연결의 폐쇄형이다.",
        "",
        "각 구간은 새 프로세스에서 1초 예열하고 3초 채점했다. 성공 RPS에 배출 시간을 포함했다. CPU는 채점과 배출을 감싼 제품 cgroup의 사용자·시스템 시간을 성공 수로 나눈 µs다. PSS는 200ms 간격 표본 중 채점 창 내부 최고치다. 절대값은 판별 중앙값, 변화율은 같은 블록의 짝별 변화율 중앙값이다.",
        "",
    ]

    def table(header, rows):
        fields = header.split("|")
        lines.append("| " + " | ".join(fields) + " |")
        lines.append("|" + "---|" * len(fields))
        for row in rows:
            require(len(fields) == len(row), "table columns")
            lines.append(
                "| " + " | ".join("—" if x is None else str(x) for x in row) + " |"
            )
        lines.append("")

    def pct(n):
        return f"{n:+.3f}%"

    def both(g, k):
        return " → ".join(
            f"{arm[k]:,.3f}" if arm[k] is not None else "—"
            for arm in g["arms"].values()
        )

    comparisons = [
        *((case + " K → N0", groups[case]) for case in "FWH"),
        ("H N0 → N1", d["feature"]),
    ]
    table(
        "조건|성공 RPS|변화|CPU µs|변화|p99 ms|변화|PSS KiB|변화",
        [
            [
                c,
                *[
                    cell
                    for k in ("rps", "cpu", "p99", "pss")
                    for cell in (both(g, k), pct(g["median_pct"][k]))
                ],
            ]
            for c, g in comparisons
        ],
    )
    table(
        "기본 경로|CPU +5% 초과|RPS −5% 초과 하락|p99 두 배 초과|RPS 하락|PSS +5% 초과|경보",
        [
            [
                c,
                *[f"{g['exceedances'][k]}/4" for k in ("cpu", "rps", "p99")],
                f"{g['losses']}/4",
                f"{g['exceedances']['pss']}/4",
                ", ".join(g["alerts"]) or "없음",
            ]
            for c, g in groups.items()
        ],
    )
    lines.extend(
        [
            "K/K는 F·W 각각 한 쌍이고 N0/N1은 전단 입력을 고정한 H 두 쌍이다. 둘 다 기본 경로의 네 쌍과 별도로 계산했다. 표의 실행 순서와 무관하게 K/K는 두 번째를 첫 번째와, 주 비교는 N0을 K와, 정책 비용은 N1을 N0과 비교했다.",
            "",
        ]
    )
    ratios = []
    for case, g in comparisons:
        keys = (
            ["N0→N1", "N1→N0"]
            if g is d["feature"]
            else ["K→N0", "N0→K", "N0→K", "K→N0"]
        )
        values = list(zip(keys, g["pairs"], strict=True))
        if "KK" in g:
            values.insert(0, ("K→K", g["KK"]))
        ratios.extend(
            [
                [
                    case[0],
                    key,
                    *[pct(pair[k]) for k in ("rps", "cpu", "p99", "pss", "fds")],
                ]
                for key, pair in values
            ]
        )
    table("조건|실행 순서|Δ RPS|Δ CPU/성공|Δ p99|Δ PSS|Δ FD", ratios)

    lines.extend(
        [
            "### 전단 입력과 소비량 대조",
            "",
            "전단을 모의한 발생기가 두 판에 같은 XFF 필드를 보냈다. N1은 루프백 전단만 신뢰하고 합성 주소 한 개만 허용했다. 속도 한도는 초당 100만 건, 초기 잔량 4,096개, 주소 상한 32개다. 시작 시 별도 GET의 원점 수신 XFF를 확인했다. 종료 시 소비량은 이 한 건과 예열·채점을 합친 원점 수신 수와 대조했다. 관리 조회는 배출과 유휴 표본 수집 후에만 실행했다.",
            "",
        ]
    )
    table(
        "번호|판|첫 원점 XFF|예열·채점 포함 전체 수신|버킷 소비|채점 성공|채점 오류",
        [
            [
                r["index"],
                r["arm"],
                r["receipt"]["xff"],
                r["receipt"]["calls"],
                r["receipt"]["debits"],
                r["ok"],
                r["errors"],
            ]
            for r in samples
            if r["group"] == "feature"
        ],
    )
    fixed = [r for r in samples if r["case"] == "F"]
    lines.extend(
        [
            "### F 예약 지연",
            "",
            f"각 구간의 예약 36,000건을 검산했다. E p99 ≤10ms와 실패·미발송 합계 ≤36건을 함께 만족한 구간은 {sum(s['slo'] for s in fixed)}/{len(fixed)}개다. D는 출발 대기, R은 출발 후 본문 검증까지, E는 같은 요청의 D+R이다. R에는 클라이언트와 원점 시간이 포함된다. p99는 히스토그램 버킷 상한이다. E 상위 1%는 건별 E 순으로 뽑아 D·R 합계를 해당 건수로 나눴다.",
            "",
        ]
    )
    table(
        "번호|판|D p99 ms|R p99 ms|E p99 ms|상위 건수|상위 평균 D ms|상위 평균 R ms|E 10ms 초과|D만|R만|둘 다|합계만|판정",
        [
            [
                s["index"],
                s["arm"],
                *[f"{s[k]:.3f}" for k in ("launch_p99", "service_p99", "p99")],
                s["top"]["n"],
                *[f"{s['top'][k]['sum_ns'] / s['top']['n'] / 1e6:.3f}" for k in "DR"],
                s["late"]["n"],
                *[
                    s["late"]["over10"][k]
                    for k in ("D_only", "R_only", "both", "sum_only")
                ],
                "통과" if s["slo"] else "미달",
            ]
            for s in fixed
        ],
    )
    lines.extend(
        [
            "### 개별 시료",
            "",
            "1~4는 동일판, 5~28은 주 비교, 29~32는 정책 비용이다. 응답 성공은 본문까지 확인했다. 익명·파일은 각 시료의 PSS 최고 시점과 같은 시점이며 FD는 채점 전후 표본을 포함한 최고치다. 신규 원점 연결은 성공 1만 건당 수락 수, 미사용은 요청 없이 닫힌 수다. 실행 대기는 양 끝에서 식별한 같은 스레드들의 합이다.",
            "",
        ]
    )
    table(
        "번호|조건|판|성공|오류|미발송|시간 초과|RPS|CPU µs|p50 ms|p95 ms|p99 ms",
        [
            [
                *[
                    s[k]
                    for k in (
                        "index",
                        "case",
                        "arm",
                        "ok",
                        "errors",
                        "missed",
                        "timeouts",
                    )
                ],
                f"{s['rps']:,.1f}",
                *[f"{s[k]:.3f}" for k in ("cpu", "p50", "p95", "p99")],
            ]
            for s in samples
        ],
    )
    table(
        "번호|판|PSS KiB|익명 KiB|파일 KiB|FD|신규/1만|미사용|발생기 대기 ms|제품 대기 ms|원점 대기 ms",
        [
            [
                *[s[k] for k in ("index", "arm", "pss", "anon", "file", "fds")],
                f"{s['new_per_10k']:.2f}",
                s["unused"],
                *[
                    f"{s[k]:.1f}"
                    for k in ("client_wait_ms", "server_wait_ms", "origin_wait_ms")
                ],
            ]
            for s in samples
        ],
    )
    return "\n".join(lines)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("--csv", action="store_true")
    p.add_argument("--markdown", action="store_true")
    args = p.parse_args()
    if not __debug__:
        p.error("requires assertions")
    result = verify(args.root, save=args.csv)
    print(
        markdown(result)
        if args.markdown
        else json.dumps(result, sort_keys=True, allow_nan=False, indent=2)
    )
