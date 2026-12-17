"""Rebuild M36 service state from TLS, probe, server and origin observations."""

import hashlib
import importlib.util
import json
import re
from copy import deepcopy
from pathlib import Path

from m36_memory import validate

HERE = Path(__file__).resolve().parent
SHOP = HERE.parent / "examples/m35"
spec = importlib.util.spec_from_file_location("m36_service_replay", SHOP / "replay.py")
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)
need = replay.need
CAP = 45
AXES = ("http", "tls", "session", "policy", "status", "empty", "history")
IDLE = (
    "connections",
    "active_requests",
    "active_sse",
    "upstream_in_use",
    "upstream_waiting",
    "retired_generations",
    "auth_jobs_active",
)
CYCLES = 24
SIZES = (1, 4, 8, 16, 24)
SERVICE = (
    "start",
    "warm",
    "excluded",
    "held",
    "rotated",
    "still_down",
    "partial",
    "clear",
    "update",
    "invalid",
    "rollback",
    "recovery",
    "quiet",
)
HISTORY = ("empty", "history")


def sha(b):
    return hashlib.sha256(b).hexdigest()


def document(variant, ports):
    text = (SHOP / "orders.toml.in").read_text()
    for key, value in ports.items():
        text = text.replace("@" + key + "@", f"127.0.0.1:{value}")
    if variant in ("http", "tls"):
        a, b = text.split("[site.route.forward_auth]")
        text = a + "[[site.route]]" + b.split("[[site.route]]", 1)[1]
    if variant in ("http", "tls", "session"):
        text = "".join(
            s
            for s in text.splitlines(keepends=True)
            if not s.startswith(
                ("fail_duration_ms =", "max_fails =", "unhealthy_status =")
            )
        )
    if variant == "http":
        text = re.sub(r"^tls = .*$", 'tls = "off"', text, flags=re.MULTILINE)
        text = re.sub(r"^https_listen = .*\n", "", text, flags=re.MULTILINE)
    return text


def cycle_config(port, origin, generation):
    return f'''[server]
http_listen = "127.0.0.1:{port}"
[upstream.shop]
targets = ["http://127.0.0.1:{origin}"]
idle_timeout_ms = 60
[[site]]
host = "orders.test"
tls = "off"
[[site.route]]
upstream = "shop"
request_headers = {{ X-Generation = "{generation}" }}
response_headers = {{ X-Generation = "{generation}" }}
'''


def plan(cpus, binaries):
    names = [
        HERE / "m36_life.py",
        Path(__file__).resolve(),
        HERE / "m36_memory.py",
        *sorted(SHOP.glob("*.py")),
        SHOP / "orders.toml.in",
    ]
    sources = [
        HERE.parent / x
        for x in json.loads((HERE / "results/m35/demo.plan.json").read_bytes())[
            "sources"
        ]
    ]
    return {
        "schema": "m36-life-1",
        "cpus": cpus,
        "binaries": binaries,
        "sources": {
            str(f.relative_to(HERE.parent)): sha(f.read_bytes())
            for f in names + sources
        },
        "cap_s": CAP,
        "estimate_s": {
            "fresh_process_controls": 5,
            "orders": 16,
            "cycles": 9,
            "setup_cleanup": 5,
        },
        "order": [f"K/{x}" for x in AXES]
        + ["K/service", "B/service", "B/cycles", "K/cycles"],
        "service": replay.CONTRACT,
        "points": list(SERVICE),
        "controls": [
            "4 fresh sessions adding TLS, session auth and passive window. Same one clean origin GET.",
            "8 status calls versus none on same policy before final observation",
            "256 rotations of two long-lived leaves versus 256 alternations with one-day leaf",
            "24 cycles per release. Old SSE consumes one slot through reload. Confirm new generation, disconnect SSE, observe upstream idle expiration (60 ms) and no remaining peers or permits.",
        ],
        "cycle_config": cycle_config(0, 0, 1),
        "held_cycles": list(SIZES),
        "cycles": CYCLES,
    }


def memory(points, names):
    need(set(points) == set(names), "memory phases")
    identity = set()
    prev = 0
    for name in names:
        m = points[name]
        validate(m)
        identity.add((m["pid"], m["start"], m["scope"]))
        need(m["phase"] == name and m["t_ns"] > prev, "measurement timing")
        prev = m["end_ns"]
    need(len(identity) == 1, "replaced process")


def mini(m):
    return {k: m[k] for k in ("pss", "anon", "file", "fd", "threads")}


def service_trial(row):
    memory(row["points"], SERVICE)
    need(not row["mixed"] and set(row["samples"]) == set(SERVICE), "stages")
    audited = replay.check(row)
    need(audited["contracts"] == 19, "M35")
    return {
        "contract_count": audited["contracts"],
        "counts": audited["counts"],
        "points": {
            k: {
                **mini(row["points"][k]),
                **{
                    key: row["samples"][k][key]
                    for key in (
                        "generation",
                        "upstream",
                        "runtime_tasks",
                        "active_requests",
                        "upstream_in_use",
                        "upstream_waiting",
                        "retired_generations",
                    )
                },
            }
            for k in SERVICE
        },
    }


def axis(row, key):
    need(
        not row["secret_hits"]
        and row["config"] == sha(document(key, row["ports"]).encode()),
        "control input",
    )
    stages = ["ready", "served", "observed"]
    if key in HISTORY:
        stages += ["published", "read"]
        full = key == "history"
        count = 256 if full else 0
        need(
            row["changes"] == [[1, 1]] * 256 and row["before_events"] == 0,
            "manual reloads",
        )
        need(
            row["history"] == {"latest": count, "capacity": 256, "overwritten": 0},
            "history stats",
        )
        expected = []
        for seq in range(1, count + 1):
            odd = seq % 2 == 1
            leaf = row["leaves"]["new" if odd else "old"]
            risk = "critical" if odd else "normal"
            previous = "normal" if odd else "critical"
            expected.append(
                [
                    seq,
                    "orders.test",
                    1,
                    seq + 1,
                    "manual_reload",
                    risk,
                    previous,
                    leaf["end"],
                ]
            )
        need(row["events"] == expected, "misattributed events")
        ttl = row["leaves"]["new"]["end"] - row["start_utc"]
        need(0 < ttl < 3 * 86400 if full else ttl > 14 * 86400, "control leaf")
    memory(row["points"], stages)
    need(len(row["queries"]) == (8 if key == "status" else 0), "query count")
    last = row["points"]["served"]["end_ns"]
    for t0, t1, g in row["queries"]:
        need(
            last < t0 < t1 < row["points"]["observed"]["t_ns"] and g == 1,
            "query window",
        )
        last = t1
    need(
        {p["target"] for p in row["probes"]} == {"A", "B"}
        and all(p["status"] == 200 and p["valid"] for p in row["probes"]),
        "invalid probes",
    )
    auth = key not in ("http", "tls")
    need(len(row["orders"]) == 1 and len(row["auth"]) == int(auth), "control routing")
    order = row["orders"][0]
    need(
        order["target"] == "A"
        and order["method"] == "GET"
        and order["status"] == 200
        and order["uri"]
        and order["body"]
        and order["clean"]
        and order["identity"] == auth,
        "control origin",
    )
    if auth:
        a = row["auth"][0]
        need(
            a["valid"]
            and a["id"] == order["id"] == 1
            and a["status"] == 204
            and a["user"] == order["user"],
            "authentication",
        )
    if key != "http":
        need(
            row["tls"]["probe"]["fingerprint"] == row["leaves"]["old"]["fingerprint"]
            and not row["tls"]["probe"]["resumed"],
            "TLS",
        )
    need(
        row["active"]["generation"] == row["active"]["requests_total"] == 1,
        "control generation",
    )
    return {
        "points": {n: mini(row["points"][n]) for n in stages},
        "upstream": row["upstream"],
        "alarms": len(row.get("events", [])),
        "connect_us": round(row["connect_ns"] / 1000, 2),
        "request_us": round(row["request_ns"] / 1000, 2),
    }


def cycle(row):
    names = ["warm"]
    receipts = ["1"]
    paths = ["/once/0"]
    for i in range(1, CYCLES + 1):
        if i in SIZES:
            names.append(f"held{i}")
        names.append(f"quiet{i}")
        receipts.extend([str(i), str(i + 1)])
        paths.extend([f"/events/{i}", f"/once/{i}"])
    names.append("end")
    points = row["points"]
    memory({k: r["memory"] for k, r in points.items()}, names)
    need(not row["errors"] and row["delivered"] == receipts, "client revisions")
    need(
        row["revisions"]
        == [
            sha(cycle_config(row["http"], row["origin"], gen).encode())
            for gen in range(1, CYCLES + 2)
        ],
        "generation configurations",
    )
    need(
        [(r[1], r[2]) for r in row["received"]]
        == list(zip(paths, receipts, strict=True)),
        "origin paths and revisions",
    )
    io = row["io"]
    live = 0
    for _, delta in io:
        live += delta
        need(live >= 0 and delta in (1, -1), "socket lifetime")
    need(live == 0, "socket leak")
    shown = {}
    for phase in names:
        r = points[phase]
        m = r["memory"]
        state = r["state"]
        held = phase.startswith("held")
        num = (
            0
            if phase == "warm"
            else CYCLES
            if phase == "end"
            else int(phase.removeprefix("held").removeprefix("quiet"))
        )
        need(
            state["generation"] == num + 1
            and state["reload_success_total"] == num
            and state["retired_aborted_total"] == 0
            and state["requests_total"] == 2 * num + 1 - int(held),
            "cycle counter",
        )
        need(
            sum(delta for t, delta in io if t <= m["t_ns"]) == r["peers"],
            "peer mismatch",
        )
        if held:
            need(
                r["peers"]
                == state["active_sse"]
                == state["upstream_in_use"]
                == state["retired_generations"]
                == state["active_requests"]
                == 1,
                "retained SSE",
            )
            start, _, _, end = row["received"][2 * num - 1]
            need(
                start < m["t_ns"] < row["received"][2 * num][0] < end,
                "premature cancellation",
            )
        else:
            need(
                not r["peers"]
                and not any(state[k] for k in IDLE)
                and state["pools"] == 1,
                "retained resources",
            )
            if num:
                need(row["received"][2 * num - 1][3] < m["t_ns"], "premature quiet")
        shown[phase] = {
            **mini(m),
            **{
                k: state[k]
                for k in (
                    "generation",
                    "runtime_tasks",
                    "retired_generations",
                    "active_requests",
                    "upstream_in_use",
                    "upstream_waiting",
                    "pools",
                )
            },
            "peers": r["peers"],
        }
    return {
        "points": shown,
        "cycles": CYCLES,
        "cancelled": state["cancelled_total"],
        "end_minus_warm": shown["end"]["pss"] - shown["warm"]["pss"],
    }


def negative(rows):
    tests = {
        "remaining_generation": (
            "B/cycles",
            cycle,
            lambda d: d["points"]["end"]["state"].update(retired_generations=1),
        ),
        "missing_socket": ("B/cycles", cycle, lambda d: d["io"].pop()),
        "order_lost": ("B/service", service_trial, lambda d: d["orders"].pop()),
        "unapproved_delivery": (
            "K/service",
            service_trial,
            lambda d: d["orders"][0].update(id=d["auth"][0]["id"]),
        ),
        "identity": (
            "B/service",
            service_trial,
            lambda d: d["orders"][0].update(identity=False),
        ),
        "generation": (
            "B/service",
            service_trial,
            lambda d: d["samples"]["invalid"].update(generation=3),
        ),
        "cert_identity": (
            "B/service",
            service_trial,
            lambda d: d["tls"]["fresh"].update(
                fingerprint=d["tls"]["old"]["fingerprint"]
            ),
        ),
        "event_origin": (
            "K/history",
            lambda d: axis(d, "history"),
            lambda d: d["events"][1].__setitem__(1, "other.test"),
        ),
    }
    for label, (name, check, mutate) in tests.items():
        d = deepcopy(rows[name])
        mutate(d)
        try:
            check(d)
        except (ValueError, AssertionError, KeyError):
            continue
        raise ValueError("accepted " + label)
    return sorted(tests)


def verify(out):
    out = Path(out)
    if out.is_dir():
        out = out / "life.json"
    seal = out.with_suffix(".plan.json")
    frozen = json.loads(seal.read_bytes())
    need(
        frozen == plan(frozen["cpus"], frozen["binaries"])
        and set(frozen["binaries"]) == {"K", "B"}
        and len(frozen["cpus"]) == 2,
        "plan mismatch",
    )
    d = json.loads(out.read_bytes())
    need(
        not d.get("failure")
        and d["plan_sha256"] == sha(seal.read_bytes())
        and 0 < d["elapsed"] <= CAP,
        "incomplete",
    )
    rows = d["rows"]
    need(
        set(rows) == set(frozen["order"])
        and sum(r["elapsed"] for r in rows.values()) <= d["elapsed"],
        "missing process",
    )
    summary = {
        "service": {},
        "cycles": {},
        "features": {},
        "elapsed": d["elapsed"],
        "binaries": frozen["binaries"],
    }
    scopes = set()
    stop = 0
    for tag in frozen["order"]:
        row = rows[tag]
        arm, key = tag.split("/")
        need(
            row["live"] == frozen["binaries"][arm]
            and row["cpus"] == frozen["cpus"]
            and row["dedicated"]
            and not row["hits"]
            and row["stopped"],
            "identity or cleanup",
        )
        if key == "service":
            summary["service"][arm] = service_trial(row)
            samples = row["points"].values()
        elif key == "cycles":
            summary["cycles"][arm] = cycle(row)
            samples = [p["memory"] for p in row["points"].values()]
        else:
            summary["features"][key] = axis(row, key)
            samples = row["points"].values()
        need(min(m["t_ns"] for m in samples) > stop, "trial overlap")
        stop = max(m["end_ns"] for m in samples)
        scopes.add(next(iter(samples))["scope"])
    need(len(scopes) == len(rows), "scope reuse")
    summary["rejected"] = negative(rows)
    return summary


def markdown(summary):
    """Emit simple tables usable by both Markdown and an offline HTML renderer."""
    lines = []

    def h(title):
        lines.extend(["", "### " + title, ""])

    def p(text):
        lines.extend(["", text, ""])

    def table(head):
        lines.extend(
            [
                "",
                "| " + head.replace("|", " | ") + " |",
                "|" + "---|" * (1 + head.count("|")),
            ]
        )

    def add(*values):
        lines.append(
            "| "
            + " | ".join(str(v) if v is not None else "미측정" for v in values)
            + " |"
        )

    h("기능별 추가 비용")
    p(
        "K를 매번 다시 기동했다. 두 이름과 A/B 점검을 유지하고 인증서 적용 후 외부 인증, 업무 실패 창 순으로 추가했다. 같은 GET 한 건에 대해 연결한 시점부터 요청 직전까지와 송신부터 본문 확인까지를 분리했다. 연결 시간에는 소켓 생성과 검증용 TLS 문맥 구성이 포함된다. 각 행은 한 번의 관측이며 순수 기능별 할당량은 아니다."
    )
    f = summary["features"]
    table(
        "구성|점검 후 PSS KiB|GET 후 PSS|익명|파일|전 단계 대비|연결 µs|첫 GET µs|A/B/인증 소켓"
    )
    prev = None
    for name, label in zip(AXES, ("HTTP", "TLS", "외부 인증", "업무 실패 창")):
        a = f[name]
        s = a["points"]["served"]
        add(
            label,
            a["points"]["ready"]["pss"],
            s["pss"],
            s["anon"],
            s["file"],
            "—" if prev is None else s["pss"] - prev,
            a["connect_us"],
            a["request_us"],
            "/".join(str(a["upstream"][k]) for k in ("A", "B", "auth")),
        )
        prev = s["pss"]
    p(
        "서로 다른 프로세스에서 GET 후 같은 단계의 상태 조회와 수동 인증서 교체를 대조했다. 두 교체군은 빈 이력 조회 후 인증서를 각각 256번 바꿨다. 마지막 이력 조회 전과 후를 나누었다. 등급 변화가 있을 때는 위험 로그 출력 비용도 포함된다."
    )
    table(
        "대조|GET 후 KiB|대기·상태 조회 후|256회 교체 후|교체 후 익명|이력 조회 후|전환 보관 수"
    )
    for key, label in zip(
        ("policy", "status", "empty", "history"),
        ("조회 없음", "상태 8회", "정상 교체", "긴급·정상 교대"),
        strict=True,
    ):
        a = f[key]["points"]
        add(
            label,
            a["served"]["pss"],
            a["observed"]["pss"],
            a.get("published", {}).get("pss", "—"),
            a.get("published", {}).get("anon", "—"),
            a.get("read", {}).get("pss", "—"),
            f[key]["alarms"] if key in HISTORY else "—",
        )
    h("주문 서비스의 장애와 설정 원복")
    p(
        "두 판 모두 M35 합성 서비스의 19개 계약을 다시 확인했다. 두 번의 503 이후 B의 H2 SSE를 유지한 채 인증서 교체, 실패 만료, 설정 변경·거절·원복을 실행했다. 표의 첫 숫자는 K, 다음은 B다. 상태와 메모리는 인접한 별도 표본이며 허가는 사용 중인 상류 슬롯이다."
    )
    table("단계|PSS KiB|익명|파일|FD|태스크|활성|허가|대기|은퇴 세대|A·B·인증 연결 합")
    for phase, label in (
        ("start", "기동"),
        ("warm", "예열"),
        ("excluded", "A 제외"),
        ("held", "B 스트림"),
        ("rotated", "인증서 교체"),
        ("partial", "부분 만료"),
        ("clear", "만료"),
        ("update", "변경"),
        ("invalid", "거절"),
        ("rollback", "원복"),
        ("quiet", "부하 해제"),
    ):
        items = [summary["service"][x]["points"][phase] for x in "KB"]
        add(
            label,
            *[
                " / ".join(
                    str(sum(s[k].values()))
                    if k == "upstream"
                    else str(s[k] if s[k] is not None else "미측정")
                    for s in items
                )
                for k in (
                    "pss",
                    "anon",
                    "file",
                    "fd",
                    "runtime_tasks",
                    "active_requests",
                    "upstream_in_use",
                    "upstream_waiting",
                    "retired_generations",
                    "upstream",
                )
            ],
        )
    h("반복 재로드와 회수")
    p(
        "별도 HTTP 서비스에서 원점 한 개와 60ms 유휴 시한을 사용했다. 매 회차 SSE가 이전 세대를 보유한 상태에서 새 GET의 세대와 원점 수신을 대조했다. SSE를 취소하고 원점 소켓과 허가가 모두 회수된 뒤 다음 회차로 넘어갔다. 마지막 정리 표본은 24회차 정지 후 200ms 뒤다."
    )
    table("판|회차|PSS KiB|익명|파일|FD|태스크|활성|허가|대기|은퇴 세대|원점 연결")
    for x in "KB":
        shown = summary["cycles"][x]["points"]
        for key in [
            "warm",
            *[k for n in SIZES for k in (f"held{n}", f"quiet{n}")],
            "end",
        ]:
            label = (
                key.replace("warm", "예열")
                .replace("held", "보유 ")
                .replace("quiet", "정리 ")
                .replace("end", "마지막")
            )
            add(
                x,
                label,
                *[
                    shown[key][k]
                    for k in (
                        "pss",
                        "anon",
                        "file",
                        "fd",
                        "runtime_tasks",
                        "active_requests",
                        "upstream_in_use",
                        "upstream_waiting",
                        "retired_generations",
                        "peers",
                    )
                ],
            )
    k, b = (summary["cycles"][x]["end_minus_warm"] for x in "KB")
    p(
        f"예열과 마지막의 PSS 차이는 K {k:+,} KiB, B {b:+,} KiB였다. 각 단계의 활성 요청·허가·대기·은퇴 세대·원점 연결 수가 모두 0인 정지점끼리 비교했다. 24회 결과로 장기 누수 유무를 확정할 수 없다."
    )
    return "\n".join(lines).strip() + "\n"
