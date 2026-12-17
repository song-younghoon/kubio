"""Separate F-only X/K diagnostic. Does not add a pair to the B decision."""

import argparse
import os
import signal
import time
from pathlib import Path
from statistics import median

from experiment import checkpoint, digest, exclusive, stamp
from m8 import expire
from m8_report import require
from m20 import fingerprint, persist
from m35_perf import job
from m35_score import score_one
from m36_perf import clean, once, plan, prepare
from m36_perf_verify import memory, read, spec_check, verify_order


def supplement(root, meta):
    cfg = plan()
    cfg.update(
        jobs=[
            job("historical", "F", arm, block, pos)
            for block, order in enumerate(("XK", "KX"), 1)
            for pos, arm in enumerate(order, 1)
        ],
        budget=26,
        estimate_s=2 + 4 * 5 + 3,
        gates=["supplement only; do not change K/B decisions"],
    )
    return {
        "schema": "m36-fixed/1",
        "meta": meta,
        "cfg": cfg,
        "runner": digest(Path(__file__)),
        "primary_sha256": digest(root / "perf.json"),
    }


def primary(root):
    d = read(root / "perf.json")
    require(
        d["schema"] == "m36-perf/1" and d["cfg"] == plan() and d["complete"],
        "primary required",
    )
    require(
        all(d[k] == v for k, v in read(root / "perf.plan.json").items()), "primary seal"
    )
    verify_order(d)
    spec_check(d["meta"])
    wall = read(root / "perf.wall.json")
    require(wall["ok"] and d["elapsed_s"] <= wall["seconds"] <= 180 - 29, "L2 budget")
    return d


def run(out, dry):
    start = time.monotonic()
    root = out.parent
    folder = root / "fixed"
    require(
        out.name == "fixed.json" and not out.exists() and not folder.exists(),
        "fresh fixed.json required",
    )
    d = primary(root)
    source, bins = prepare()
    spec = supplement(root, source["meta"])
    data = clean(spec)
    require(data["meta"] == d["meta"], "primary inputs changed")
    seal = out.with_suffix(".plan.json")
    if dry:
        require(not seal.exists(), "new plan required")
        checkpoint(seal, data)
        print("F historical X K K X 4 x (1+3s) + preparation + cleanup 25/26s")
        return
    require(read(seal) == data, "dry-run seal changed")
    folder.mkdir(mode=0o700)
    old = signal.signal(signal.SIGALRM, expire)
    data.update(complete=False, rows=[], started_utc=stamp())
    try:
        signal.setitimer(
            signal.ITIMER_REAL, max(0.001, 23 - (time.monotonic() - start))
        )
        for i, j in enumerate(spec["cfg"]["jobs"], 1):
            now = time.monotonic()
            require(now - start + 4.8 < 23, "F diagnostic budget")
            row = {
                "job": j,
                "start_s": now - start,
                "start_mono": now,
                "started_utc": stamp(),
                "load": os.getloadavg(),
            }
            result = once(folder / "perf.json", i, row, spec, bins)
            data["rows"].append(result)
            persist(out, data)
            print(i, j["arm"], result["metrics"]["ok"], flush=True)
        data["complete"] = True
    except BaseException as exc:
        data["interrupted"] = type(exc).__name__
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        data.update(elapsed_s=time.monotonic() - start, end_utc=stamp())
        persist(out, data)


def samples(d, folder, seen):
    prev = 0
    rows = []
    for i, r in enumerate(d["rows"], 1):
        if r["job"]["case"] != "F":
            continue
        require(
            r["digest"] == fingerprint({k: v for k, v in r.items() if k != "digest"}),
            "F sample hash",
        )
        require(prev <= r["start_s"] and r["elapsed_s"] >= 4, "overlapping samples")
        prev = r["start_s"] + r["elapsed_s"]
        identity = (r["first"]["pid"], r["first"]["start"])
        require(identity not in seen, "recycled process")
        seen.add(identity)
        s = score_one(r, d["meta"], d["cfg"], folder, i)
        s.update(m35_pss=s["pss"], **memory(r))
        s["shared"] = bool(r["other_copies"] or r["copies_at_exit"] != 1)
        s["warmup_errors"] = r["warmup"]["errors"]
        require(
            s["ok"] + s["errors"] + s["missed"] == s["planned"] == 36000,
            "F denominator",
        )
        for g in (s["top"], s["late"]):
            if g["n"]:
                require(
                    g["E"]["sum_ns"] == g["D"]["sum_ns"] + g["R"]["sum_ns"],
                    "unpaired tail",
                )
        rows.append(s)
    require(prev <= d["elapsed_s"] <= d["cfg"]["budget"], "elapsed")
    return rows


def verify(root):
    root = Path(root)
    d = primary(root)
    fixed = read(root / "fixed.json")
    seal = supplement(root, d["meta"])
    require(
        seal == read(root / "fixed.plan.json")
        and all(fixed[k] == v for k, v in seal.items()),
        "supplement inputs",
    )
    jobs = [r["job"] for r in fixed["rows"]]
    require(
        fixed["complete"]
        and jobs == seal["cfg"]["jobs"]
        and "".join(j["arm"] for j in jobs) == "XKKX",
        "F order",
    )
    require(
        d["rows"][-1]["quiet"]["t_ns"] < fixed["rows"][0]["launch_ns"],
        "diagnostic overlap",
    )
    seen = set()
    original = samples(d, root, seen)
    extra = samples(fixed, root / "fixed", seen)
    require(len(original) == 10 and len(extra) == 4, "F sample counts")
    return {
        "original": original,
        "extra": extra,
        "elapsed_s": fixed["elapsed_s"],
        "diagnostic_only": True,
    }


def dr(g):
    if not g["n"]:
        return "—"
    return "/".join(f"{g[k]['sum_ns'] / g['n'] / 1e6:.3f}" for k in ("D", "R"))


def markdown(summary):
    original = summary["original"]
    extra = summary["extra"]
    text = [
        "## F 지연과 실행 대기",
        "",
        "앞의 K/K와 K/B는 기존 F 원장을 다시 읽은 값이다. 마지막 X/K 네 구간은 별도 진단이며 후보 채점에는 포함하지 않는다. 구간별 36,000건을 예약했다. 시간 단위는 ms다.",
        "",
        "|군·순번|판|성공/오류/미발송|E p99|D p99|R p99|발생기 대기|제품 대기|원점 대기|상위 1% 평균 D/R|10 ms 초과 건수|초과 평균 D/R|D만/R만/둘 다/합만|",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for s in original + extra:
        name = {"main": "K/B", "repeat": "K/K", "historical": "X/K"}[s["group"]]
        late = s["late"]
        reasons = "/".join(
            str(late["over10"][k]) for k in ("D_only", "R_only", "both", "sum_only")
        )
        text.append(
            f"|{name} {s['index']}|{s['arm']}|{s['ok']}/{s['errors']}/{s['missed']}|{s['p99']:.3f}|{s['launch_p99']:.3f}|{s['service_p99']:.3f}|{s['client_wait_ms']:.1f}|{s['server_wait_ms']:.1f}|{s['origin_wait_ms']:.1f}|{dr(s['top'])}|{late['n']}|{dr(late)}|{reasons}|"
        )
    text.extend(
        [
            "",
            "E 상위 1%와 10 ms 초과는 해당 성공 요청의 출발 전 지연 D와 출발 후 완료까지의 R을 짝지어 평균했다. 세 p99는 별도 분포다. 대기는 각 역할의 스레드 실행 큐 대기 합이며 개별 요청이나 특정 프로세스에 지연 원인을 귀속할 수 없다.",
            "",
            "|K/B 주 비교|E p99 중앙값 ms|상위 1% 평균 D ms|상위 1% 평균 R ms|D 비중|",
            "|---|---|---|---|---|",
        ]
    )
    for arm in "KB":
        rows = [s for s in original if s["group"] == "main" and s["arm"] == arm]
        total = {k: sum(s["top"][k]["sum_ns"] for s in rows) for k in "EDR"}
        denom = sum(s["top"]["n"] for s in rows) * 1e6
        text.append(
            f"|{arm}|{median(s['p99'] for s in rows):.3f}|{total['D'] / denom:.3f}|{total['R'] / denom:.3f}|{100 * total['D'] / total['E']:.1f}%|"
        )
    text.extend(
        [
            "",
            "|X/K 보조 F|판|채점 최고 PSS KiB|익명|파일|공유 메모리|채점 중앙 PSS|유휴 PSS|품질|",
            "|---|---|---|---|---|---|---|---|---|",
        ]
    )
    for s in extra:
        ok = s["slo"] and not (s["shared"] or s["errors"] or s["warmup_errors"])
        text.append(
            f"|{s['index']}|{s['arm']}|{s['pss']}|{s['anon']}|{s['file']}|{s['shmem']}|{s['median_pss']}|{s['quiet_pss']}|{'통과' if ok else '주의'}|"
        )
    return "\n".join(text) + "\n"


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    with exclusive():
        run(args.output.resolve(), args.dry_run)
