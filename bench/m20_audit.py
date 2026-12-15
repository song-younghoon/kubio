"""Replay sealed M20 records, never launch a server or need an archived executable."""

import argparse
import csv
import io
import json
import math
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
from statistics import median

from experiment import passed
from m8_report import parity, require
from m10_resources import LIMITS
from m11_cpu import usage
from m17 import delta
from m20 import HERE, M19, PROFILES, fingerprint, plan
from m20_counts import TOTALS, check_window
from m20_sample import FD, NAMES, command, normalized
from products import PINS, digest


def identities(meta):
    manifest = json.loads((M19 / "m20.json").read_text())
    require(manifest == meta["releases"], "wrong M19 manifest")
    arms = meta["products"]
    require(
        set(arms).isdisjoint(meta["absent"]) and set(arms) | set(meta["absent"]) == set(NAMES),
        "unexplained missing product",
    )
    for a, prod in arms.items():
        name = NAMES[a]
        if name == "kubio":
            group = "general" if a == "K" else "pgo"
            pin = manifest["files"][group]
            require(
                prod["path"].endswith("/dist/m19/" + group + "/kubio")
                and prod["features"] == pin["features"]
                and prod["output"] == pin["version"],
                "M19 executable mix-up",
            )
        else:
            pin = PINS[name]
            require(prod["version"] == pin["version"] and prod["source"] == pin["url"], "binary release")
        require(
            pin["sha256"] == prod["sha256"]
            and prod["path"] == meta["paths"][a]
            and meta["env"]["executable"][a] == {k: prod[k] for k in ("bytes", "sha256")},
            "product identity",
        )
    if {"K", "P"} <= set(arms):
        require(
            meta["templates"]["K"] == meta["templates"]["P"] and arms["K"]["sha256"] != arms["P"]["sha256"],
            "inconsistent K/P",
        )


def check_config(r, meta, cfg):
    a, case = r["job"]["arm"], r["job"]["case"]
    addr = r["origin"]["addr"]
    origin = int(addr.split(":")[1])
    require(addr == f"127.0.0.1:{origin}", "origin loopback")
    certs = Path(meta["paths"]["driver"]).parent / "m8-certs"
    if a == "direct":
        require(r["target"] == origin and "server" not in r, "unexpected server")
    else:
        http, https = r["http"], r["https"]
        require(
            r["exit"] == 0
            and len({http, https, origin}) == 3
            and r["target"] == (https if case in "SMT" else http),
            "proxy exit or target",
        )
        require(
            normalized(r["files"], r["folder"], http, https, origin) == meta["templates"][a]
            and r["command"][:4] == ["prlimit", f"--nofile={FD}:{FD}", "--", meta["paths"][a]],
            "configuration or executable mismatch",
        )
        if cfg["phase"] == "L1":
            parity(
                {
                    "job": {"product": a},
                    "parity": r["parity"],
                    "tls": r["secure"],
                    "configs": {k: sha256(v.encode()).hexdigest() for k, v in r["files"].items()},
                }
            )
            f = r["forward"]
            require(
                f["uri"] == "/api?parity"
                and f["method"] == "GET"
                and f["parity"]
                == {
                    "forwarded": None,
                    "host": addr,
                    "x-forwarded-for": "127.0.0.1",
                    "x-forwarded-host": "manual.test",
                    "x-forwarded-proto": "http",
                },
                "forwarded headers",
            )
    require(
        r["driver_command"] == command(meta["paths"]["driver"], r["target"], cfg, case, certs),
        "wrong driver command",
    )


def check_traffic(r, cfg):
    events, w, m = r["origin_events"], r["warmup"], r["metrics"]
    case = r["job"]["case"]
    last = 0
    for k in ("initial", "warm", "before", "after"):
        event = events[k]
        require(last < event["begin_ns"] <= event["end_ns"], "reordered origin snapshot")
        last = event["end_ns"]
        o = event["stats"]
        require(
            0 <= o["connections"] <= o["calls"] == o["h1"]
            and 0 <= o["unused"] <= o["closed"] <= o["accepted"]
            and o["connections"] + o["unused"] <= o["accepted"],
            "origin cumulative ledger",
        )
    a, b, c, d = (events[k]["stats"] for k in ("initial", "warm", "before", "after"))
    t = r["window_ns"]
    first = 10 if cfg["phase"] == "L1" else int(r["job"]["arm"] != "direct")
    require(
        a["calls"] == first
        and b["calls"] == c["calls"]
        and events["before"]["end_ns"] <= t["sent"] < t["received"] <= events["after"]["begin_ns"]
        and t["external"] == t["received"] - t["sent"]
        and t["elapsed"] == m["duration_ns"] + m["drain_ns"]
        and 0 <= t["external"] - t["elapsed"] < 100_000_000,
        "timing or stray requests",
    )
    peers = []
    for win, duration, lo, hi, key, event in (
        (w, cfg["warmup"], a, b, "warmup_origin", "ready"),
        (m, cfg["duration"], c, d, "upstream", "result"),
    ):
        require(win["event"] == event, "driver window order")
        peers.append(check_window(win, case, duration, r["target"]))
        up = r[key]
        require(
            up == delta(lo, hi)
            and all(type(n) is int and n >= 0 for n in up.values())
            and win["ok"] <= up["calls"] == up["h1"] <= win["started"]
            and up["first"] <= up["calls"]
            and up["unused"] <= up["closed"],
            "unexpected retries, missing visit or accounting mismatch",
        )
        require(
            hi["method"] == "GET" and hi["uri"] == ("/api/medium" if case == "D" else "/api"),
            "unexpected origin path",
        )
    require(peers[0] == peers[1], "warm socket replacement")


def cpu_seconds(scopes):
    """Nested threads are diagnostics. Exactly one charge per process scope."""
    require(len({s["cgroup"] for s in scopes}) == len(scopes), "repeated CPU scope")
    cpu = 0
    for item in scopes:
        user, system = item["user_s"], item["system_s"]
        require(
            min(user, system) >= 0
            and math.isclose(item["cpu_s"], user + system, abs_tol=1e-9)
            and abs(item["cpu_s"] - item["usage_s"]) < 0.01,
            "CPU accounting",
        )
        cpu += user + system
    return cpu


def resources(r, meta):
    a = r["job"]["arm"]
    layout = meta["layout"]
    scopes, members = set(), set()
    z, t = r["resources"], r["window_ns"]
    require(r["host"]["busy_pct"] == usage(r["host"]["first"], r["host"]["last"]), "host load")
    mapping = {
        "client": ("client", "driver", "client"),
        "servers": ("server", a, "product"),
        "origin": ("origin", "rust", "origin"),
    }
    if a == "direct":
        mapping["servers"] = mapping.pop("origin")
        require(not z["origin"], "double counted direct backend")
    for role, (proc, key, place) in mapping.items():
        p = r[proc]
        (s,) = z[role]
        cpus = sorted(layout[place])
        require(
            p["path"] == meta["paths"][key]
            and p["pid"] == s["pid"] in s["members"]
            and p["info"]["cpus"] == cpus
            and s["processes"] == len(s["members"]) == (3 if key == "N" else 1)
            and not s["churn"],
            "placement, identity or process count",
        )
        require(s["cgroup"] not in scopes and not members.intersection(s["members"]), "aliased scope")
        scopes.add(s["cgroup"])
        members.update(s["members"])
        if key != "N":
            require(p["env"]["GOMAXPROCS"] == p["env"]["TOKIO_WORKER_THREADS"] == str(len(cpus)), "CPU hint")
        if key == "driver":
            require(r["metrics"]["gomaxprocs"] == r["warmup"]["gomaxprocs"] == len(cpus), "driver parallelism")
        if place == "product":
            require(p["info"]["fd_limit"] == [str(FD)] * 2 and s["peak_fds"] <= FD, "FD budget")
        require(
            s["begin_ns"] <= t["sent"]
            and s["end_ns"] >= t["received"]
            and s["end_ns"] - s["begin_ns"] - t["external"] < 100_000_000
            and s["samples"] >= 2
            and all(
                frame["affinity_before"] == frame["affinity_after"] == cpus and frame["pid"] in s["members"]
                for frame in s["threads"]
            ),
            "CPU window or thread placement",
        )
        require(
            all(value == s["peak_" + k] and value > 0 for k, value in z["peak"][role].items())
            and s["peak_memory_kib"] <= LIMITS[role],
            "inconsistent memory sample",
        )
    require(sorted(members) == r["reaped"] and r["idle"]["pss_kib"] > 0, "cleanup or idle memory")
    return {k: cpu_seconds(z[k]) for k in ("servers", "client", "origin")}


def workers(r):
    if r["job"]["arm"] != "N":
        return {"nginx": [], "nginx_ok": [], "nginx_rps": [], "nginx_cores": []}
    m = r["metrics"]
    (s,) = r["resources"]["servers"]
    pids = sorted(set(s["members"]) - {s["pid"]})
    counts = {p["client_port"]: p["ok"] for p in m["sockets"]}
    owners = r["owners"]
    require(
        sorted(map(int, owners)) == pids and sorted(x for v in owners.values() for x in v) == sorted(counts),
        "NGINX socket coverage",
    )
    ok = [sum(counts[x] for x in owners[str(pid)]) for pid in pids]
    cpu = [sum(t["runtime_ns"] for t in s["threads"] if t["pid"] == pid) / 1e9 / m["seconds"] for pid in pids]
    return {
        "nginx": [len(owners[str(pid)]) for pid in pids],
        "nginx_ok": ok,
        "nginx_rps": [n / m["seconds"] for n in ok],
        "nginx_cores": cpu,
    }


def sample(r, meta, cfg):
    base = dict(phase=cfg["phase"], **r["job"], start_s=r["start_s"])
    if "failure" in r:
        return dict(base, valid=False, reason=r["failure"])
    check_config(r, meta, cfg)
    check_traffic(r, cfg)
    times = resources(r, meta)
    m, up = r["metrics"], r["upstream"]
    allocated = r["resources"]["peak"]["servers"]
    seconds, ok, total = m["seconds"], m["ok"], m["verified_bytes"]
    require(ok > 0 and up["calls"] > 0 and total > 0 and times["servers"] > 0, "zero denominator")
    direct = base["arm"] == "direct"
    cpu = times["servers"]
    reuse = up["calls"] - up["first"]
    slo = passed(m, m["planned"]) if base["case"] == "F" else None
    (server,) = r["resources"]["servers"]
    tokio = sorted(
        (t for t in server["threads"] if t["name"] == "tokio-rt-worker"), key=lambda t: -t["runtime_ns"]
    )
    busy = r["host"]["busy_pct"]
    siblings = {
        str(c) for v in meta["layout"]["product"] for c in meta["layout"]["siblings"][str(v)].split(",")
    } - set(map(str, meta["layout"]["product"]))
    return dict(
        base,
        tokio_ms=[t["runtime_ns"] / 1e6 for t in tokio],
        runqueue_ms=[t["runqueue_ns"] / 1e6 for t in tokio],
        host_product_busy=sum(busy[str(i)] for i in meta["layout"]["product"]) / 100,
        host_sibling_busy=sum(busy[c] for c in siblings) / 100,
        throttle_us=sum(
            v.get("throttled_usec", 0) - r["throttle_before"][k].get("throttled_usec", 0)
            for k, v in r["throttle_after"].items()
        ),
        **{k: m[k] for k in TOTALS if k != "reused"},
        **workers(r),
        valid=True,
        seconds=seconds,
        rps=ok / seconds,
        cpu=cpu * 1e6 / ok,
        p50=m["p50_ms"],
        p95=m["p95_ms"],
        p99=m["p99_ms"],
        launch_p99=m["launch_p99_ms"],
        service_p99=m["service_p99_ms"],
        drain_ms=m["drain_ns"] / 1e6,
        pss=allocated["pss_kib"],
        idle_pss=r["idle"]["pss_kib"],
        fds=allocated["fds"],
        server_cores=None if direct else cpu / seconds,
        client_cores=times["client"] / seconds,
        origin_cores=(cpu if direct else times["origin"]) / seconds,
        slo=slo,
        new=up["connections"],
        first=up["first"],
        unused=up["unused"],
        closed=up["closed"],
        reused=reuse,
        reuse=100 * reuse / up["calls"],
        new_per_10k=10000 * up["connections"] / ok,
        mib_s=total / 2**20 / seconds,
        cpu_ms_gib=cpu * 1000 * 2**30 / total,
        sockets=m["client_connections"],
        streams=max(s["peak"] for s in m["sockets"]),
    )


def audit_stage(raw, sealed, previous, wall, overhead, *, partial=False):
    require(
        all(raw[k] == sealed[k] for k in ("schema", "meta", "cfg", "previous_sha256"))
        and raw["schema"] == "m20"
        and raw["previous_sha256"] == previous,
        "seal or phase chain",
    )
    meta, cfg = raw["meta"], raw["cfg"]
    identities(meta)
    arms = "".join(a for a in NAMES if a in meta["products"])
    require(cfg == plan(cfg["profile"], arms, overhead), "plan or order changed")
    rows = raw["rows"]
    require(
        [r["job"] for r in rows] == cfg["jobs"][: len(rows)]
        and (partial or (len(rows) == len(cfg["jobs"]) and raw["complete"] and not raw["in_flight"])),
        "missing, duplicate, unfinished or reordered sample",
    )
    require(0 < raw["elapsed_s"] <= wall + 0.01 <= cfg["budget"] + 0.01, "elapsed time or budget")
    previous_stop = 0
    result = []
    for r in rows:
        require(r["digest"] == fingerprint({k: v for k, v in r.items() if k != "digest"}), "modified sample")
        require(previous_stop <= r["start_s"] and r["elapsed_s"] > 0, "overlap")
        previous_stop = r["start_s"] + r["elapsed_s"]
        try:
            s = sample(r, meta, cfg)
        except (ValueError, KeyError) as e:
            raise ValueError(f"{cfg['phase']} {r['job']} {e}") from e
        result.append(s)
    require(previous_stop <= raw["elapsed_s"] + 0.001, "stage truncated")
    return result


def pooled(hist):
    """A request-weighted distribution, independent of the median of trial p99s."""
    total = sum(hist.values())
    require(total > 0, "empty histogram")
    result = {"ok": total}
    for p in (50, 95, 99):
        rank = (p * total + 99) // 100
        for upper, n in sorted(hist.items()):
            rank -= n
            if rank <= 0:
                result[f"p{p}"] = upper / 1e6
                break
    return result


def groups(root):
    histograms = defaultdict(Counter)
    for phase in ("L2", "L3"):
        for r in json.loads((root / (phase + ".json")).read_text())["rows"]:
            if "failure" in r or r["job"]["arm"] == "direct":
                continue
            key = r["job"]["case"] + r["job"]["arm"]
            histograms[key].update({int(t): n for t, n in r["metrics"]["histogram"].items()})
    return {key: pooled(hist) for key, hist in histograms.items()}


def load(root, profiles=PROFILES):
    samples, elapsed, hashes = [], {}, {}
    meta = previous = None
    overhead = 1.2
    for profile in profiles:
        phase = PROFILES[profile][0]
        path = root / (phase + ".json")
        raw = json.loads(path.read_text())
        seal = json.loads(path.with_suffix(".plan.json").read_text())
        elapsed[phase] = float(path.with_suffix(".time").read_text())
        require(raw["cfg"]["profile"] == profile and (meta is None or meta == raw["meta"]), "mixed campaigns")
        stage = audit_stage(raw, seal, previous, elapsed[phase], overhead)
        if phase == "L1":
            require(all(s["valid"] for s in stage), "failed preflight")
            overhead = 0.7
        else:
            samples.extend(stage)
            if phase == "L2":
                overhead = max(0.7, round(max(r["elapsed_s"] - 3 for r in raw["rows"]) + 0.35, 3))
        meta = raw["meta"]
        previous = hashes[phase] = digest(path)
    return meta, samples, elapsed, hashes


def headroom(samples):
    result = {}
    for case in "HWD":
        rows = [s for s in samples if s["case"] == case and s["valid"] and not s["errors"] and not s["missed"]]
        direct = [s["rps"] for s in rows if s["arm"] == "direct"]
        other = [s["rps"] for s in rows if s["arm"] != "direct"]
        result[case] = median(direct) / max(other) if direct and other else None
    return result


def replay(root, check):
    meta, samples, elapsed, hashes = load(root)
    notes = json.loads((root / "notes.json").read_text())
    require(notes.get("raw_sha256") == hashes, "review observations against these exact raw trials")
    products = {a: dict(prod) for a, prod in meta["products"].items()}
    for a, prod in products.items():
        prod["features"] = {
            "K": "default, http3 포함 · 일반 release",
            "P": "default, http3 포함 · ThinLTO, 단일 코드 생성 단위, PGO",
            "C": "공식 Go 빌드 · reverse_proxy, h1/h2, TLS",
            "N": "OSS · http_proxy, http_ssl, http_v2 · 마스터와 워커",
            "T": "공식 Go 빌드 · file provider, h1/h2, TLS",
        }[a]
    data = {
        "pooled": groups(root),
        "date": notes["date"],
        "analysis": notes["analysis"],
        "limit": notes["limit"],
        "environment": notes["environment"],
        "policy": notes["policy"],
        "products": products,
        "elapsed": elapsed,
        "samples": samples,
        "headroom": headroom(samples),
        "raw_sha256": hashes,
    }
    buf = io.StringIO()
    cols = list(dict.fromkeys(k for s in samples for k in s))
    writer = csv.DictWriter(buf, fieldnames=cols, lineterminator="\n")
    writer.writeheader()
    writer.writerows(samples)
    for file, text in [
        ("samples.csv", buf.getvalue()),
        ("summary.json", json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"),
    ]:
        if check:
            require((root / file).read_text() == text, "stale " + file)
        else:
            (root / file).write_text(text)
    return data


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=HERE / "results/m20")
    p.add_argument("--check", action="store_true")
    args = p.parse_args()
    report = replay(args.root, args.check)
    print("Audited", len(report["samples"]), "samples", report["elapsed"], report["headroom"])
