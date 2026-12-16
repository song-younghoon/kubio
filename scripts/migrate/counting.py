"""Count completed active probes only. No I/O, scheduling or request simulation."""

CHOICE = "caddy-2.11.9"
POLICY = "caddy_2_11_9"
SCHEMA = "kubio.probe-compare.v1"
SEMANTICS = ("probe_passes_semantics", "probe_fails_semantics")
LIMITS = (
    "Caddy 2.11.9의 점검 횟수만 비교합니다. Kubio는 직전 점검 완료부터 다음 간격을 잽니다.",
    "Caddy 점검은 중첩될 수 있어 같은 원점도 완료 순서와 실제 전환 시점이 달라집니다.",
    "기존 즉시 제외가 켜진 풀만 업무 장애 시 점검 진행을 무효화합니다. 별도 실패 창은 능동 점검과 독립적입니다.",
    "동일한 평문 풀을 재로드하면 능동 제외와 수동 실패의 잔여 기간을 인계합니다. 점검 진행 횟수는 새로 셉니다.",
)


def incompatible(item):
    return (
        item["decision"] in ("unsupported", "invalid") and item["code"] not in SEMANTICS
    )


def selection(report, mappings, choice, auth_input=None):
    """Give each file one outcome, preserving orthogonal inputs separately."""
    affected = [
        row["pool"]
        for row in report["probe_pools"]
        if max(row["passes"], row["fails"]) > 1
    ]
    selected = affected if choice == CHOICE else []
    if report["status"] != "ready":
        mode = "blocked"
    elif selected or any(row.get("forward_auth") for row in report["items"]):
        mode = "policy"
    else:
        mode = "mapping" if mappings else "automatic"
    report["selection"] = {
        "mode": mode,
        "mappings": sorted(mappings),
        "probe_counting": choice,
        "pools": selected,
        "limits": list(LIMITS) if choice or affected else [],
    }

    if auth_input is not None:
        report["selection"]["auth_input"] = auth_input


def transition(up, progress, outcome, passes, fails, *, consecutive):
    if up == (outcome == "S"):
        return up, 0 if consecutive else progress
    progress += 1
    if progress == (fails if up else passes):
        return not up, 0
    return up, progress


def compare(report, name, initial, sequence):
    """Compare one target. Inputs are valid results in completion order."""
    pools = report["probe_pools"]
    matches = [p for p in pools if name is None or name == p["pool"]]
    error = None
    if any(incompatible(item) for item in report["items"]):
        error = "입력의 다른 차단 사유를 inspect로 확인하고 수정한 뒤 다시 비교하세요."
    elif not pools:
        error = "비교할 능동 점검 풀이 없습니다. health_uri를 확인하세요. 업무 실패 창은 inspect에서 확인할 수 있습니다."
    elif len(matches) != 1:
        error = "inspect의 점검 풀 목록에서 한 개를 골라 --pool로 지정하세요."
    if error:
        return {
            "schema": SCHEMA,
            "status": "blocked",
            "pools": [p["pool"] for p in pools],
            "reason": error,
        }

    pool = matches[0]
    states = {"K": (initial == "up", 0), "X": (initial == "up", 0)}
    intervals = []
    steps = []
    for i, outcome in enumerate(sequence, 1):
        step = {"step": i, "result": outcome}
        for key, state in states.items():
            up, progress = transition(
                *state, outcome, pool["passes"], pool["fails"], consecutive=key == "K"
            )
            states[key] = up, progress
            step[key] = {"up": up, "progress": progress}
        steps.append(step)
        if step["K"]["up"] != step["X"]["up"]:
            if intervals and intervals[-1][1] == i - 1:
                intervals[-1][1] = i
            else:
                intervals.append([i, i])

    result = {
        "schema": SCHEMA,
        "status": "compared",
        **pool,
        "initial": initial,
        "sequence": sequence,
        "steps": steps,
        "first_difference": intervals[0][0] if intervals else None,
        "first_progress_difference": next(
            (s["step"] for s in steps if s["K"]["progress"] != s["X"]["progress"]), None
        ),
        "intervals": intervals,
        "routing": (
            "단일 원점이 제외된 동안에는 요청을 받지 못하고 이 풀은 503을 반환합니다."
            if pool["targets"] == 1
            else "제외된 원점은 요청을 받지 못합니다. 다른 정상 원점이 있으면 대신 처리할 수 있습니다."
        ),
        "limits": list(LIMITS),
    }
    for item in report["items"]:
        branch = item.get("branch", {})
        business = branch.get("pool", {})
        if business.get("name") == pool["pool"] and "window" in business:
            result["window"] = business["window"] | {
                "rank": branch["rank"],
                "auth": branch["auth"],
                "origins": business["targets"],
            }
            result["routing"] = (
                "비교 결과는 능동 점검만 반영합니다. 인증 거절은 업무 실패를 늘리지 않습니다. 상태 중복과 헤더 지연은 각각 셉니다. "
                "점검 성공 뒤에도 수동 실패가 임계값 미만으로 줄어야 이 원점으로 전달합니다."
            )
            break
    return result


def render_preview(result):
    if result["status"] == "blocked":
        return result["reason"] + "  " + ", ".join(result["pools"])

    def state(cell):
        return ("가용" if cell["up"] else "제외") + f" {cell['progress']}"

    lines = [
        f"{result['site']} {result['path']}  {result['pool']}  원점 {result['targets']}개",
        f"시작 {result['initial']}  제외 {result['fails']}회  복귀 {result['passes']}회",
        "유효한 점검 완료 직후의 상태와 다음 전환 진행 횟수입니다.",
        "순번  결과  K 연속     X 전환 사이 누적",
    ]
    if window := result.get("window"):
        name = result["pool"]
        source = "기본값" if window["max_fails_source"] == "caddy_default" else "명시값"
        lines[2:2] = [
            f"{result['line']}:{result['column']}  분기 {window['rank']} {window['auth']}  upstream.{name}.targets = "
            + ", ".join(window["origins"]),
            f"P17  fail_duration_ms = {window['fail_duration_ms']}  max_fails = {window['max_fails']} ({source})",
            f"unhealthy_status = {window['unhealthy_status'] or '없음'}  unhealthy_latency_ms = {window['unhealthy_latency_ms'] or '없음'}",
        ]
    for row in result["steps"]:
        lines.append(
            f"{row['step']:4}  {row['result']}     {state(row['K'])}     {state(row['X'])}"
        )
    intervals = ", ".join(
        str(a) if a == b else f"{a}~{b}" for a, b in result["intervals"]
    )
    lines.extend(
        [
            f"최초 진행 횟수 차이 {result['first_progress_difference'] or '없음'}",
            f"최초 가용성 차이 {result['first_difference'] or '없음'}  가용성이 다른 구간 {intervals or '없음'}",
            result["routing"],
            *result["limits"],
        ]
    )
    return "\n".join(lines)
