"""Reconstruct the L2 gates from individual unmodified observations without running a load."""

import argparse
import csv
import io
import json
import re
from copy import deepcopy
from pathlib import Path
from statistics import median

from experiment import digest
from m8_report import require
from m11_cpu import _placement
from m20 import fingerprint
from m35_score import CSV, compare_blocks, delta, score_one
from m36_memory import validate
from m36_perf import HERE, INPUTS, plan

MORE = (
    "score_samples",
    "score_t_ns",
    "median_pss",
    "anon",
    "file",
    "shmem",
    "unclassified",
    "clean",
    "dirty",
    "score_rss",
    "score_fd",
    "score_threads",
    "m35_pss",
    "listen_pss",
    "first_pss",
    "quiet_pss",
    "launch_ms",
    "ready_success_ms",
    "first_ms",
    "cg_current",
    "cg_peak",
    "cg_anon",
    "cg_file",
    "cg_sock",
    "drain_ms",
    "exact_p99",
)
METRICS = (
    "pss",
    "anon",
    "file",
    "m35_pss",
    "median_pss",
    "rps",
    "cpu",
    "new_per_10k",
    "p50",
    "p95",
    "p99",
    "launch_ms",
    "first_ms",
    "ready_success_ms",
)
ARMS = "XKB"
NS = 1_000_000_000


def read(path):
    return json.loads(path.read_bytes())


def spec_check(meta):
    prev = read(HERE / "results/m35/perf.plan.json")["meta"]
    require(
        meta["env"]["inputs"] == {name: digest(HERE / name) for name in INPUTS},
        "tool hash",
    )
    require(meta["env"]["versions"]["rust"].startswith("rustc 1.100.1 "), "compiler")
    paths = {a: f"$WORK/{a}/target/release/kubio" for a in ARMS}
    paths.update(
        driver="$WORK/m22load", rust="$WORK/origin20-target/release/rust-origin"
    )
    require(meta["paths"] == paths, "executables")
    old_root = str(Path(prev["paths"]["driver"]).parent)
    template = prev["templates"]["K"]["kubio.toml"].replace(old_root, "$WORK")
    require(
        meta["templates"] == {a: {"kubio.toml": template} for a in ARMS},
        "configuration drift",
    )
    for a in "XK":
        prior = prev["builds"][a]
        require(
            meta["builds"][a] == {**prior, "source": f"$WORK/{a}"}, "X/K source drift"
        )
    k = meta["builds"]["K"]["inputs"]
    candidate = meta["builds"]["B"]["inputs"]
    require(
        all(
            candidate[key] == k[key]
            for key in ("Cargo.toml", "Cargo.lock", "rust-toolchain.toml")
        )
        and candidate != k,
        "candidate inputs",
    )
    layout = meta["layout"]
    require(
        {r: layout[r] for r in ("client", "product", "origin")}
        == _placement(set(layout["allowed"]), layout["siblings"]),
        "physical cores",
    )
    for spec in meta["env"]["executable"].values():
        require(
            spec["bytes"] > 0 and re.fullmatch("[a-f0-9]{64}", spec["sha256"]),
            "release hash",
        )
    hashes = {k: v["sha256"] for k, v in meta["env"]["executable"].items()}
    require(
        hashes.keys() == paths.keys() and len(set(hashes.values())) == len(paths),
        "binary count",
    )
    return hashes


def verify_order(d):
    expected = [
        ("repeat", case, 1, position, "K") for case in "FW" for position in (1, 2)
    ]
    expected += [
        ("main", case, block, pos, a)
        for case in "FWH"
        for block, order in enumerate(("KB", "BK", "BK", "KB"), 1)
        for pos, a in enumerate(order, 1)
    ]
    expected += [
        ("historical", c, 1, pos, a)
        for c, order in (("H", "XK"), ("W", "KX"))
        for pos, a in enumerate(order, 1)
    ]
    jobs = [r["job"] for r in d["rows"]]
    require(
        jobs == d["cfg"]["jobs"]
        and [(j["group"], j["case"], j["block"], j["pos"], j["arm"]) for j in jobs]
        == expected,
        "missing or reordered block",
    )


def check_sequence(rows, scope):
    prev = 0
    identity = rows[0]["start"]
    for r in rows:
        validate(r)
        require(
            not r.keys() & {"maps"}
            and r["pid"] == scope["pid"]
            and r["scope"] == scope["cgroup"]
            and r["start"] == identity,
            "process identity",
        )
        require(prev < r["t_ns"] <= r["end_ns"], "sample order")
        prev = r["end_ns"]


def memory(r):
    win = r["window_ns"]
    finished = win["received"]
    earliest = win["sent"]
    latest = finished - win["elapsed"]
    cutoff = earliest + 3 * NS
    frames = r["frames"]
    require(
        len(frames) > 10
        and all(set(v) == {"client", "origin", "servers"} for v in frames),
        "frame set",
    )
    for role in ("servers", "origin", "client"):
        samples = [f[role] for f in frames]
        (scope,) = r["resources"][role]
        check_sequence(samples, scope)
        require(
            len(samples) == scope["samples"]
            and samples[0]["end_ns"] < earliest
            and samples[-1]["t_ns"] >= finished,
            "sampling coverage",
        )
        # The external go/receive messages enclose the driver's window. Exclude
        # any observations not known to be completely inside every possible one.
        for s in samples:
            t = s["t_ns"]
            if t < earliest:
                phase = "armed"
            elif t < latest:
                phase = "start_edge"
            elif s["end_ns"] < cutoff:
                phase = "score"
            else:
                phase = "end_edge" if t < finished else "drained"
            require(s["phase"] == phase, "observation boundary")
        high = {
            "rss_kib": max(v["rss"] for v in samples),
            "pss_kib": max(v["pss"] for v in samples),
            "memory_kib": (max(v["cgroup"]["current"] for v in samples) + 1023) // 1024,
            "fds": max(v["fd"] for v in samples),
        }
        require(
            high == r["resources"]["peak"][role]
            and all(scope["peak_" + key] == val for key, val in high.items()),
            "M35 peak",
        )
    samples = [f["servers"] for f in frames]
    warm = r["warming"]
    check_sequence(
        [r["bound"], r["first"], *warm, *samples, r["quiet"]],
        r["resources"]["servers"][0],
    )
    require(
        r["launch_ns"]
        < r["listening_ns"]
        <= r["bound"]["t_ns"]
        < r["request_ns"]
        < r["success_ns"]
        <= r["first"]["t_ns"]
        and r["first"]["pss"] == r["idle"]["pss_kib"],
        "startup",
    )
    require(
        (r["bound"]["phase"], r["first"]["phase"], r["quiet"]["phase"])
        == ("listening", "first", "idle")
        and r["quiet"]["t_ns"] - samples[-1]["end_ns"] >= 50_000_000,
        "idle",
    )
    require(
        len(warm) >= 3
        and all(
            v["phase"] == "warmup"
            and r["origin_events"]["initial"]["end_ns"]
            < v["t_ns"]
            < r["origin_events"]["warm"]["begin_ns"]
            for v in warm
        ),
        "warmup",
    )
    scores = [v for v in samples if latest <= v["t_ns"] <= v["end_ns"] < cutoff]
    require(len(scores) >= 12, "insufficient 200ms samples")
    high = max(scores, key=lambda x: x["pss"])
    require(high == r["score_anchor"], "nonconcurrent peak components")
    parts = [high[k] for k in ("anon", "file", "shmem")]
    return {
        "score_samples": len(scores),
        "score_t_ns": high["t_ns"],
        "median_pss": median(v["pss"] for v in scores),
        "pss": high["pss"],
        **{k: high[k] for k in ("anon", "file", "shmem", "clean", "dirty")},
        "unclassified": None if None in parts else high["pss"] - sum(parts),
        "score_fd": high["fd"],
        "score_threads": high["threads"],
        "score_rss": high["rss"],
        "listen_pss": r["bound"]["pss"],
        "first_pss": r["first"]["pss"],
        "quiet_pss": r["quiet"]["pss"],
        "launch_ms": (r["listening_ns"] - r["launch_ns"]) / 1e6,
        "first_ms": (r["success_ns"] - r["request_ns"]) / 1e6,
        "ready_success_ms": (r["success_ns"] - r["listening_ns"]) / 1e6,
        **{"cg_" + k: v for k, v in high["cgroup"].items()},
    }


def summarize(samples, case):
    main = [v for v in samples if v["case"] == case and v["group"] == "main"]
    arms = {a: [v for v in main if v["arm"] == a] for a in "KB"}
    g = compare_blocks(arms["K"], arms["B"], case)
    g["arms"] = {
        a: {
            k: median(r[k] for r in rows)
            if all(r[k] is not None for r in rows)
            else None
            for k in METRICS
        }
        for a, rows in arms.items()
    }
    g["exceedances"]["pss"] = sum(p["pss"] > 5 for p in g["pairs"])
    if g["exceedances"]["pss"] >= 3:
        g["alerts"].append("pss")
    g["savings_kib"] = [
        k["pss"] - b["pss"] for k, b in zip(arms["K"], arms["B"], strict=True)
    ]
    if case in "FW":
        g["KK"] = delta(
            *(v for v in samples if v["group"] == "repeat" and v["case"] == case)
        )
    return g


def tamper(d):
    refused = []

    def reject(label, target, change, checker):
        obj = deepcopy(target)
        change(obj)
        try:
            checker(obj)
        except (AssertionError, ValueError, KeyError, TypeError):
            refused.append(label)
            return
        raise AssertionError("accepted " + label)

    r = d["rows"][0]
    reject("missing observation", r, lambda obj: obj["frames"].pop(2), memory)
    reject(
        "PID",
        r,
        lambda obj: obj["frames"][3]["servers"].update(pid=obj["bound"]["pid"] + 1),
        memory,
    )
    reject(
        "start",
        r,
        lambda obj: obj["frames"][2]["servers"].update(start=obj["bound"]["start"] + 1),
        memory,
    )
    reject("units", r, lambda obj: obj["quiet"].update(unit="bytes"), memory)
    reject("unknown PSS", r, lambda obj: obj["bound"].update(pss=0), memory)
    reject("missing PSS", r, lambda obj: obj["first"].update(pss=None), memory)
    reject(
        "role alias",
        r,
        lambda obj: obj["frames"][2].update(servers=obj["frames"][2]["client"]),
        memory,
    )
    # Deliberately build an impossible peak from values at different timestamps.
    for item in d["rows"]:
        points = [
            f["servers"] for f in item["frames"] if f["servers"]["phase"] == "score"
        ]
        bad = {
            k: max(v[k] for v in points)
            for k in ("anon", "file")
            if all(v[k] is not None for v in points)
        }
        if any(item["score_anchor"][k] != v for k, v in bad.items()):
            reject(
                "summed peaks",
                item,
                lambda obj, values=bad: obj["score_anchor"].update(values),
                memory,
            )
            break
    else:
        reject(
            "different observation",
            r,
            lambda obj: obj["score_anchor"].update(t_ns=1),
            memory,
        )
    reject("block order", d, lambda obj: obj["rows"].reverse(), verify_order)
    reject(
        "source digest",
        d["meta"],
        lambda obj: obj["env"]["inputs"].update({"m36_perf.py": "0" * 64}),
        spec_check,
    )
    return refused


def csv_rows(samples):
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf, fieldnames=CSV + MORE, extrasaction="ignore", lineterminator="\n"
    )
    writer.writeheader()
    writer.writerows(samples)
    return buf.getvalue()


def verify(root, *, save=False):
    root = Path(root)
    d = read(root / "perf.json")
    seal = read(root / "perf.plan.json")
    require(
        set(seal) == {"meta", "cfg", "schema"}
        and all(d[k] == v for k, v in seal.items())
        and d["schema"] == "m36-perf/1"
        and d["complete"]
        and d["cfg"] == plan(),
        "sealed inputs",
    )
    hashes = spec_check(d["meta"])
    verify_order(d)
    prev = 0
    samples = []
    seen = set()
    holds = []
    errors = []
    for i, r in enumerate(d["rows"], 1):
        require(
            r["digest"] == fingerprint({k: v for k, v in r.items() if k != "digest"}),
            "raw row digest",
        )
        require(prev <= r["start_s"] and r["elapsed_s"] >= 4, "window overlap")
        prev = r["start_s"] + r["elapsed_s"]
        identity = (r["first"]["pid"], r["first"]["start"])
        require(identity not in seen, "recycled server")
        seen.add(identity)
        s = score_one(r, d["meta"], d["cfg"], root, i)
        s.update(m35_pss=s["pss"], **memory(r))
        samples.append(s)
        if r["other_copies"] or r["copies_at_exit"] != 1:
            holds.append(f"{i} shared executable")
        if s["group"] != "historical":
            if s["errors"] or r["warmup"]["errors"]:
                errors.append(f"{i} response error")
            if s["slo"] is False:
                holds.append(f"{i} F absolute limit")
    require(prev <= d["elapsed_s"] <= d["cfg"]["budget"], "elapsed")
    groups = {case: summarize(samples, case) for case in "FWH"}
    for case, g in groups.items():
        for key in g["alerts"]:
            (errors if key in ("pss", "rps", "cpu") else holds).append(f"{case} {key}")
    path = root / "samples.csv"
    body = csv_rows(samples)
    if save and not path.exists():
        with path.open("x") as dst:
            dst.write(body)
    require(path.read_text() == body, "inconsistent CSV")
    return {
        "samples": samples,
        "groups": groups,
        "errors": errors,
        "holds": holds,
        "elapsed_s": d["elapsed_s"],
        "sha256": hashes,
        "mutations": tamper(d),
    }


def markdown(d):
    """Report from audited rows. Tables in both presentations use identical text."""
    samples = d["samples"]
    groups = d["groups"]
    lines = []

    def table(header, body):
        fields = header.split("|")
        lines.append("| " + " | ".join(fields) + " |")
        lines.append("|" + "---|" * len(fields))
        for row in body:
            require(len(row) == len(fields), "table width")
            lines.append(
                "| " + " | ".join("—" if v is None else str(v) for v in row) + " |"
            )
        lines.append("")

    def pct(x):
        return f"{x:+.3f}%"

    def pair(v, w):
        return f"{v:,.3f} → {w:,.3f}"

    def both(g, key):
        return pair(g["arms"]["K"][key], g["arms"]["B"][key])

    lines.extend(
        [
            "## 기본 프록시의 K와 B 교차 비교",
            "",
            "F는 32연결에서 초당 12,000건을 예약했다. W와 H는 각각 128·32연결의 폐쇄형이다. 각 시료는 별도 프로세스에서 1초 예열 뒤 3초 채점했다. 성공 RPS에 배출 시간을 포함하고 CPU는 채점과 배출을 감싼 제품 cgroup의 사용자·시스템 시간을 성공 수로 나눴다. 첫 표의 절대값은 판별 중앙값, 변화율은 같은 블록의 B/K 변화율 중앙값이다.",
            "",
        ]
    )
    table(
        "조건|RPS K → B|변화|CPU µs K → B|변화|p99 ms K → B|변화|PSS KiB K → B|변화",
        [
            [
                c,
                *[
                    item
                    for key in ("rps", "cpu", "p99", "pss")
                    for item in (both(g, key), pct(g["median_pct"][key]))
                ],
            ]
            for c, g in groups.items()
        ],
    )
    table(
        "조건|CPU +5% 초과|RPS −5% 초과 하락|PSS +5% 초과|p99 두 배 초과|RPS 하락|경보",
        [
            [
                c,
                *[f"{g['exceedances'][key]}/4" for key in ("cpu", "rps", "pss", "p99")],
                f"{g['losses']}/4",
                ", ".join(g["alerts"]) or "없음",
            ]
            for c, g in groups.items()
        ],
    )
    lines.extend(
        [
            "CPU·RPS·PSS의 5% 기준은 각각 3쌍 이상에서 채택 중단이다. p99 두 배 초과 2쌍 이상, W 처리량 4쌍 모두 감소와 F 절대 기준 미달은 조사·보류 사유다. K/K는 각 한 쌍의 변동만 보여 준다.",
            "",
        ]
    )
    table(
        "조건|구분|Δ RPS|Δ CPU/성공|Δ p99|Δ PSS|Δ FD",
        [
            [c, label, *[pct(pair[key]) for key in ("rps", "cpu", "p99", "pss", "fds")]]
            for c, g in groups.items()
            for label, pair in [
                *([("K/K", g["KK"])] if "KK" in g else []),
                *[
                    (f"{i} · {name}", v)
                    for i, (name, v) in enumerate(
                        zip(("KB", "BK", "BK", "KB"), g["pairs"], strict=True), 1
                    )
                ],
            ]
        ],
    )
    lines.extend(
        [
            "## X에서 K로 변한 메모리의 새 진단",
            "",
            "M35와 같은 방식의 PSS 최고치는 시작 신호 전후와 배출 뒤의 마지막 표본을 포함한다. 아래 채점 최고치는 보수적으로 측정 창 안에 있는 표본 중 전체 PSS가 가장 큰 한 시점이다. 각 진단은 한 쌍뿐이고 제품 판정에서는 제외했다. 차이는 KiB다.",
            "",
        ]
    )
    historical = [r for r in samples if r["group"] == "historical"]
    table(
        "조건|X → K 채점 최고|K−X|익명 차이|파일 차이|채점 중앙값 차이|M35 방식 차이|유휴 차이",
        [
            [
                c,
                pair(x["pss"], k["pss"]),
                *[
                    None if None in (x[key], k[key]) else k[key] - x[key]
                    for key in (
                        "pss",
                        "anon",
                        "file",
                        "median_pss",
                        "m35_pss",
                        "quiet_pss",
                    )
                ],
            ]
            for c in "HW"
            for x, k in [
                sorted(
                    (r for r in historical if r["case"] == c),
                    key=lambda r: r["arm"],
                    reverse=True,
                )
            ]
        ],
    )
    lines.extend(
        [
            "## 기본 경로의 시료와 기동 비용",
            "",
            "번호는 실행 순서다. 1~4는 K/K, 5~28은 주 비교, 29~32는 X와 K의 진단이다. 첫 응답은 TCP 연결 가능 확인 뒤 발송한 첫 1 KiB 요청이다. 준비부터 응답까지는 실행 파일·CPU 확인과 첫 메모리 표본 시간이 포함된다. 청취까지는 프로세스 기동과 1ms 간격 연결 확인을 포함한다.",
            "",
        ]
    )
    table(
        "번호|조건|판|청취까지 ms|준비부터 응답 ms|첫 요청 ms|청취 PSS|첫 응답 PSS|채점 표본|중앙 PSS|최고 PSS|M35 방식|배출 ms|유휴 PSS",
        [
            [
                r["index"],
                r["case"],
                r["arm"],
                *[f"{r[k]:.3f}" for k in ("launch_ms", "ready_success_ms", "first_ms")],
                *[
                    r[k]
                    for k in (
                        "listen_pss",
                        "first_pss",
                        "score_samples",
                        "median_pss",
                        "pss",
                        "m35_pss",
                    )
                ],
                f"{r['drain_ms']:.3f}",
                r["quiet_pss"],
            ]
            for r in samples
        ],
    )
    lines.extend(
        [
            "표본은 약 200ms 간격으로 수집했다. 채점은 발생기 시작 신호 직전과 배출 완료 수신에서 역산한 가능한 구간들의 교집합이다. 짧은 배출 동안 표본을 얻지 못해도 마지막 완료 후 표본을 별도로 저장했다. 유휴는 클라이언트 종료 50ms 후이며 유휴 원점 연결이 남을 수 있다.",
            "",
        ]
    )
    table(
        "번호|조건|판|최고 PSS|익명|파일|공유 메모리|미분류·반올림|Private_Clean|Private_Dirty|RSS|FD|스레드",
        [
            [
                r[k]
                for k in (
                    "index",
                    "case",
                    "arm",
                    "pss",
                    "anon",
                    "file",
                    "shmem",
                    "unclassified",
                    "clean",
                    "dirty",
                    "score_rss",
                    "score_fd",
                    "score_threads",
                )
            ]
            for r in samples
        ],
    )
    lines.extend(
        [
            "단위는 KiB다. 각 행은 PSS 최고 시점의 관측치다. Private_Clean과 Private_Dirty는 별도 관점이므로 익명·파일·공유 메모리에 더하지 않는다. cgroup 표는 같은 표본에서 읽은 바이트를 KiB로 나눴다. peak는 해당 cgroup 수명 중 그때까지의 최고치다. 커널 계수가 갱신되는 시점과 PSS 표본은 다를 수 있다.",
            "",
        ]
    )
    table(
        "번호|조건|판|current|peak|anon|file|sock",
        [
            [
                r["index"],
                r["case"],
                r["arm"],
                *[
                    None if r[k] is None else f"{r[k] / 1024:.1f}"
                    for k in ("cg_current", "cg_peak", "cg_anon", "cg_file", "cg_sock")
                ],
            ]
            for r in samples
        ],
    )
    lines.extend(
        [
            "## 요청·원점·실행 대기 시료",
            "",
            "CPU는 성공당 µs, 지연과 실행 대기는 ms다. RSS와 FD는 M35 방식의 관측 최고치이며 서로 다른 시각일 수 있다. 원점 신규 연결은 성공 1만 건당 accept 수이며 미사용은 요청 없이 닫힌 개수다. 실행 대기는 양 끝에 관측된 같은 스레드의 합이다.",
            "",
        ]
    )
    table(
        "번호|조건|판|성공|오류|미발송|시한 초과|RPS|CPU|p50|p95|p99|RSS KiB|FD|신규/1만|미사용|발생기 대기|제품 대기|원점 대기",
        [
            [
                *[
                    r[k]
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
                f"{r['rps']:,.1f}",
                *[f"{r[k]:.3f}" for k in ("cpu", "p50", "p95", "p99")],
                r["rss"],
                r["fds"],
                f"{r['new_per_10k']:.2f}",
                r["unused"],
                *[
                    f"{r[k]:.1f}"
                    for k in ("client_wait_ms", "server_wait_ms", "origin_wait_ms")
                ],
            ]
            for r in samples
        ],
    )
    fixed = [r for r in samples if r["case"] == "F"]
    lines.extend(
        [
            "## F 예약 지연 분석",
            "",
            f"총 {len(fixed)}구간에서 각 36,000개 예약을 검산했다. E p99 ≤10ms와 오류·미발송 합계 ≤36건을 함께 만족한 구간은 {sum(r['slo'] for r in fixed)}개다. 각 성공의 E는 출발 대기 D와 출발 후 본문 검증까지의 R을 합친 시간이다. R은 발생기와 원점 비용도 포함한다. p99는 기존 히스토그램 버킷 상한이다. D 비중은 해당 집합에서 D 합계를 E 합계로 나눈 값이다.",
            "",
        ]
    )

    def share(items):
        return f"{items['D']['share']:.1%}" if items["n"] else "—"

    table(
        "번호|판|D p99|R p99|E p99|상위 1% 건수|상위 D 비중|10ms 초과|초과 D 비중|D만|R만|둘 다|합계만|절대 기준",
        [
            [
                r["index"],
                r["arm"],
                *[f"{r[k]:.3f}" for k in ("launch_p99", "service_p99", "p99")],
                r["top"]["n"],
                share(r["top"]),
                r["late"]["n"],
                share(r["late"]),
                *[
                    r["late"]["over10"][k]
                    for k in ("D_only", "R_only", "both", "sum_only")
                ],
                "통과" if r["slo"] else "미달",
            ]
            for r in fixed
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
