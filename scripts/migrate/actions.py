"""Terminal actions and fixed HTTP transformations supported by the migration profile."""

import hashlib
import ipaddress
import json
import re
import tomllib
from pathlib import Path

from .auth import USER_HEADER, identity, removed
from .counting import CHOICE, POLICY, incompatible
from .parser import walk
from .report import RULES, label

# v2.11.9 modules/caddyhttp/reverseproxy/healthchecks.go, on active checks
# only. Kubio's native TOML defaults are intentionally different.
PROBE_TIMERS = {
    "health_interval": ("health_interval_ms", "P15", 30_000),
    "health_timeout": ("health_timeout_ms", "P16", 5_000),
}
# These defaults coincide in both products. Report their origins without
# materializing new keys in a previously supported M24 configuration.
PROBE_DEFAULTS = {
    "health_passes": 1,
    "health_fails": 1,
    "health_method": "GET",
    "health_status": "2xx",
    "health_headers": "[none]",
}
PROBE_OPTIONS = {
    "health_uri": "P15",
    **{k: spec[1] for k, spec in PROBE_TIMERS.items()},
    **dict.fromkeys(PROBE_DEFAULTS, "P16"),
}
PROBE_FIELDS = {
    "x-probe",
    "x-health-check",
    "x-health-probe",
    "x-health",
    "x-region",
    "x-environment",
    "x-probe-id",
    "user-agent",
}
PROBE_VERIFY = (
    "대상별 점검 결과와 일반 요청 수신을 대조하고 장애·복귀 시점을 확인하세요."
)
PASSIVE_FIELDS = {
    "fail_duration": "fail_duration_ms",
    "max_fails": "max_fails",
    "unhealthy_status": "unhealthy_status",
    "unhealthy_latency": "unhealthy_latency_ms",
}
BALANCES = {"round_robin": "P06", "least_conn": "P07", "random": "P08", "first": "P11"}
SINGLE_VERIFY = "단일 원점에 능동 점검·재시도가 없습니다. Kubio 기본 수동 제외를 유지하므로 통신 장애 직후의 동작이 다를 수 있습니다."


BLOCKED = {
    "import": ("expansion", "S06"),
    "invoke": ("expansion", "S07"),
    "forward_auth": ("session_scope", "A03"),
    "map": ("scope", "R06"),
    "vars": ("scope", "R07"),
    "templates": ("unknown", "R08"),
    "path_regexp": ("match", "M16"),
    "header_regexp": ("match", "M15"),
    "expression": ("match", "M13"),
    "not": ("match", "M10"),
    "client_ip": ("match", "M11"),
    "remote_ip": ("match", "M12"),
    "dynamic": ("upstream", "P20"),
    **dict.fromkeys(PASSIVE_FIELDS, ("passive", "P17")),
    "unhealthy_request_count": ("capacity", "P18"),
    **{
        k: ("retry", "P19")
        for k in ("lb_retries", "lb_try_duration", "lb_try_interval", "lb_retry_match")
    },
    "php_fastcgi": ("upstream", "P23"),
    "tls_insecure_skip_verify": ("tls", "T02"),
    "tls_server_name": ("tls", "T03"),
    "tls_client_auth": ("tls", "T03"),
    "tls_trust_pool": ("tls", "T04"),
    "client_auth": ("tls", "L08"),
    "order": ("scope", "R05"),
    "trusted_proxies": ("header", "P05"),
    "browse": ("unknown", "F10"),
    "hide": ("unknown", "F11"),
    "pass_thru": ("unknown", "F14"),
    "stream_timeout": ("stream_deadline", "T12"),
    "flush_interval": ("stream_deadline", "T12"),
    **{key: ("probe_context", fid) for key, fid in PROBE_OPTIONS.items()},
    **{
        key: ("probe_policy", "P16")
        for key in (
            "health_body",
            "health_request_body",
            "health_port",
            "health_upstream",
            "health_follow_redirects",
        )
    },
    "log": ("unknown", "O01"),
    "abort": ("unknown", "H07"),
}


def words(n):
    return [t.value for t in n.tokens]


def reject_probe(trace, node, problem, *, directive=None):
    token = directive or node.tokens[0]
    op = token.value
    fid = PROBE_OPTIONS[op]
    for child in walk([node]):
        trace.fail(
            child,
            problem,
            [fid],
            probe_option=op if fid == "P16" else None,
            at=directive if child is node else None,
        )


def reject(trace, node, *, nested=False):
    directive = node.tokens[0].value
    spec = BLOCKED.get(directive)
    if directive in PROBE_OPTIONS:
        reject_probe(trace, node, "probe_context")
        return
    if spec:
        trace.fail(node, spec[0], [spec[1]])
    elif nested:
        trace.fail(node, "unsupported_child")
    else:
        trace.fail(node, "unknown", code="unknown_directive")
    for child in node.children or []:
        reject(trace, child, nested=True)


def safe_path(value):
    return (
        re.fullmatch(r"/[a-zA-Z0-9_./~-]{0,1023}", value) is not None
        and "//" not in value
        and not any(s in (".", "..") for s in value.split("/"))
    )


def local_path(base, name):
    if not name or ".." in Path(name).parts or any(c in name for c in "{}\r\n\0"):
        raise ValueError("path")
    return str(base / Path(name))


def address(value, loopback=False):
    try:
        ip, port = value.split(":")
        addr = ipaddress.IPv4Address(ip)
        return (not loopback or addr.is_loopback) and valid_port(port)
    except ValueError:
        return False


def valid_port(text):
    return bool(re.fullmatch("[1-9][0-9]{0,4}", text)) and int(text) <= 65535


def domain(name):
    return len(name) <= 253 and all(
        re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", s)
        for s in name.split(".")
    )


def origin(raw):
    match = re.fullmatch(r"(?:(http|h2c)://)?([a-zA-Z0-9.-]+):([0-9]+)", raw)
    if not match or not domain(match[2]) or not valid_port(match[3]):
        return None
    if match[1] and match[3] == "443":
        return None
    return (match[1] or "http") + "://" + match[2] + ":" + match[3]


def business_origin(raw):
    """Static HTTP only. Avoid legacy numeric host spellings and ambiguous ports."""
    value = origin(raw)
    if not value or not value.startswith("http://"):
        return None
    host, port = value[7:].split(":")
    if port == "443" or host == "0.0.0.0":
        return None
    if re.fullmatch(
        r"(?:0[xX][a-fA-F0-9]+|[0-9]+)(?:\.(?:0[xX][a-fA-F0-9]+|[0-9]+))*", host
    ) and not address(value[7:]):
        return None
    return value


def milliseconds(value):
    match = re.fullmatch(r"([1-9][0-9]{0,6})(ms|s|m)", value)
    if match:
        t = int(match[1]) * {"ms": 1, "s": 1000, "m": 60000}[match[2]]
        return t if t <= 86400000 else None
    return None


def probe_duration(value):
    """Single-unit durations only. Reject fractions of a millisecond without rounding."""
    match = re.fullmatch(r"([0-9]{1,7})(?:\.([0-9]{1,9}))?(ms|s|m|h)", value)
    if not match:
        return None
    whole, fraction, unit = match.groups(default="")
    scale = {"ms": 1, "s": 1000, "m": 60_000, "h": 3_600_000}[unit]
    value_ms, remainder = divmod(int(whole + fraction) * scale, 10 ** len(fraction))
    return value_ms if not remainder and 1 <= value_ms <= 3_600_000 else None


def passive_window(trace, options, pool, key):
    """One independent failure window per business origin, never on auth/probes."""
    if not options:
        return {}
    if "fail_duration" not in options:
        for item in options.values():
            trace.fail(item, "passive_window_required", ["P17"])
        return {}

    defaults = {}
    for op, field in PASSIVE_FIELDS.items():
        if op not in options:
            continue
        item = options[op]
        token = item.single_value
        raw = token.value if token else ""
        if op == "unhealthy_status":
            # v2.11.9 counts each match. Keep e.g. 503 5xx and 503 503.
            args = item.tokens[1:]
            bad = next(
                (a for a in args if not re.fullmatch("[2-5](?:[0-9]{2}|xx)", a.value)),
                None,
            )
            if bad or not 1 <= len(args) <= 16:
                trace.fail(
                    item,
                    "passive_status",
                    ["P17"],
                    at=bad or (args[16] if len(args) > 16 else None),
                )
                continue
            value = [a.value for a in args]
        elif op == "max_fails":
            if not re.fullmatch("[1-9][0-9]{0,3}", raw) or int(raw) > 1024:
                trace.fail(item, "passive_threshold", ["P17"], at=token)
                continue
            value = int(raw)
        else:
            value = probe_duration(raw)
            if value is None:
                trace.fail(item, "passive_duration", ["P17"], at=token)
                continue
        pool[field] = value
        settings = [{"target": key + field, "value": value, "source": "explicit"}]
        if op == "fail_duration" and "max_fails" not in options:
            pool["max_fails"] = 1
            defaults["max_fails"] = "max_fails"
            settings.append(
                {"target": key + "max_fails", "value": 1, "source": "caddy_default"}
            )
        trace.note(
            item,
            ["P17"],
            code="passive_" + op,
            settings=settings,
            reason=RULES["P17"]["options"][op],
            verify="인증 거절과 능동 점검은 업무 실패로 세지 않습니다. 원점별 실패와 만료 시점, 다음 요청의 수신처를 확인하세요.",
        )
    return defaults


def probe_headers(trace, node, pool, target):
    op = "health_headers"
    if len(node.tokens) != 1 or not node.children:
        reject_probe(trace, node, "probe_headers")
        return
    headers = {}
    seen = set()
    for child in node.children:
        name = child.tokens[0].value
        token = child.single_value
        if not name.isascii() or name.lower() not in PROBE_FIELDS:
            problem = "probe_header_name"
        elif name.lower() in seen:
            problem = "duplicate_probe_header"
        elif not token:
            problem = "probe_header_shape"
        elif (
            not 1 <= len(token.value) <= 256
            or not fixed(token.value)
            or token.value != token.value.strip()
            or "," in token.value
            or "$" in token.value
        ):
            problem = "probe_header_value"
        else:
            seen.add(name.lower())
            headers[name] = token.value
            trace.note(
                child,
                ["P16"],
                code="probe_header",
                probe_option=op,
                settings=[
                    {
                        "target": target + "." + name,
                        "source": "explicit",
                        "value": "[redacted]",
                    }
                ],
                verify="이 헤더가 점검에 한 번만 도착하고 일반 요청이나 다른 풀에 전달되지 않는지 확인하세요.",
            )
            continue
        trace.fail(
            child,
            problem,
            ["P16"],
            probe_option=op,
            at=token if problem == "probe_header_value" else child.tokens[0],
        )
        for sub in walk(child.children or []):
            trace.fail(sub, "probe_header_shape", ["P16"], probe_option=op)
    if len(headers) != len(node.children):
        trace.fail(node, "probe_headers", ["P16"], probe_option=op)
        return
    pool[op] = headers
    trace.note(
        node,
        ["P16"],
        code="probe_headers",
        probe_option=op,
        targets=[target],
        verify=PROBE_VERIFY,
    )


def probe_scalar(trace, op, item, pool, target, choice):
    token = item.single_value
    value = token.value if token else ""
    problem = None
    if op == "health_method":
        if value not in ("GET", "HEAD"):
            problem = "probe_method"
    elif op == "health_status":
        if not re.fullmatch("[2-5](?:[0-9]{2}|xx)", value):
            problem = "probe_status"
    elif not re.fullmatch("[1-9][0-9]{0,4}", value) or int(value) > 65535:
        problem = "probe_threshold"
    else:
        value = int(value)
        if value > 1:
            if choice == CHOICE:
                pool["health_counting"] = POLICY
            else:
                # Preserve the threshold for preview only. The blocking
                # diagnostic prevents the whole file from being serialized.
                pool[op] = value
                problem = (
                    "probe_passes_semantics"
                    if op == "health_passes"
                    else "probe_fails_semantics"
                )
    if problem:
        trace.fail(item, problem, ["P16"], at=token, probe_option=op)
        return
    pool[op] = value
    trace.note(
        item,
        ["P16"],
        code="probe_" + op.removeprefix("health_"),
        decision="policy" if isinstance(value, int) and value > 1 else "automatic",
        probe_option=op,
        settings=[{"target": target, "value": value, "source": "explicit"}],
        verify=PROBE_VERIFY,
    )


def probes(trace, options, pool, pool_key, choice):
    """Resolve just the current reverse_proxy's options after collecting the block."""
    defaults = {}
    uri = options.get("health_uri")
    if not uri or len(uri.tokens) != 2 or not safe_path(uri.tokens[1].value):
        if uri:
            trace.fail(uri, "probe_path", ["P15"], code="invalid_probe_path")
        for item in options.values():
            if item is not uri:
                reject_probe(trace, item, "probe_path_required")
        return defaults

    # Kubio omits the default HTTP port from Host. Caddy constructs its
    # active probe URL with JoinHostPort, even for port 80.
    if any(target.endswith(":80") for target in pool["targets"]):
        for item in options.values():
            reject_probe(trace, item, "probe_host_port")
        return defaults

    pool["health_path"] = uri.tokens[1].value
    settings = [
        {
            "target": pool_key + "health_path",
            "value": label(pool["health_path"]),
            "source": "explicit",
        }
    ]
    path_ids = ["P15"]
    for name, (key, fid, default) in PROBE_TIMERS.items():
        item = options.get(name)
        if item is None:
            pool[key] = default
            defaults[key] = name
            settings.append(
                {"target": pool_key + key, "value": default, "source": "caddy_default"}
            )
            if fid not in path_ids:
                path_ids.append(fid)
            continue
        if (
            len(item.tokens) != 2
            or (duration := probe_duration(item.tokens[1].value)) is None
        ):
            trace.fail(
                item,
                "probe_duration",
                [fid],
                probe_option=name if fid == "P16" else None,
                at=item.tokens[1] if len(item.tokens) == 2 else None,
            )
            continue
        pool[key] = duration
        trace.note(
            item,
            [fid],
            code="probe_timeout" if name == "health_timeout" else "probe_interval",
            probe_option=name if fid == "P16" else None,
            settings=[
                {"target": pool_key + key, "value": duration, "source": "explicit"}
            ],
            verify="느린 점검에서 해당 원점만 제외되는지 확인하고 같은 풀의 긴 일반 요청과 원점 복귀를 대조하세요.",
        )
    for name, default in PROBE_DEFAULTS.items():
        item = options.get(name)
        target = pool_key + name
        if item is None:
            settings.append(
                {
                    "target": target,
                    "value": default,
                    "source": "caddy_default",
                    "emitted": False,
                }
            )
            if "P16" not in path_ids:
                path_ids.append("P16")
        elif name == "health_headers":
            probe_headers(trace, item, pool, target)
        else:
            probe_scalar(trace, name, item, pool, target, choice)
    if "health_counting" in pool:
        if "P16" not in path_ids:
            path_ids.append("P16")
        settings.append(
            {
                "target": pool_key + "health_counting",
                "source": "policy",
                "value": POLICY,
            }
        )
    trace.note(
        uri, path_ids, code="probe_path", decision="environment", settings=settings
    )
    return defaults


def fixed(value):
    return value.isascii() and value.isprintable() and not any(c in value for c in "{}")


def edit(fields, args, side):
    if not args:
        return None
    name = args[0].removeprefix("-")
    lower = name.lower()
    if (
        not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", name)
        or lower.startswith("x-forwarded-")
        or (lower == USER_HEADER.lower() and not args[0].startswith("-"))
        or lower
        in {
            "authorization",
            "host",
            "connection",
            "content-length",
            "transfer-encoding",
            "trailer",
            "upgrade",
            "te",
            "keep-alive",
            "proxy-connection",
            "alt-svc",
            "content-range",
            "content-encoding",
            "forwarded",
            "accept-encoding",
            "proxy-authorization",
        }
    ):
        return None
    key = side + "_headers"
    remove = "remove_" + key
    if any(
        h.lower() == lower for field in (key, remove) for h in fields.get(field, ())
    ):
        return None
    if args[0].startswith("-") and len(args) == 1:
        fields.setdefault(remove, []).append(name)
        return remove
    if len(args) == 2 and name == args[0] and fixed(args[1]):
        fields.setdefault(key, {})[name] = args[1]
        return key
    return None


def respond(args):
    if not 1 <= len(args) <= 2:
        return None
    body, status = args[0], 200
    if len(args) == 2:
        if not re.fullmatch("[2-5][0-9]{2}", args[1]):
            return None
        status = int(args[1])
    elif re.fullmatch("[0-9]+", body):
        if len(body) != 3 or not 200 <= int(body) < 600:
            return None
        status, body = int(body), ""
    if any(c in body for c in "{}") or (body and status in (204, 205, 304)):
        return None
    return {"respond": {"body": body, "status": status}}


def redirect(args):
    if len(args) != 2 or args[1] not in ("307", "308"):
        return None
    target = args[0].removesuffix("?{query}")
    if not safe_path(target):
        return None
    return {
        "redirect": target,
        "redirect_status": int(args[1]),
        "preserve_query": target != args[0],
    }


def protected_pool_name(site, match, route):
    # A reload inherits exclusions by name AND equal pool configuration. Bind
    # the name to a service, not its incidental position in the branch list.
    # No account names, hashes or credentials go into the service identifier.
    context = {k: v for k, v in route.items() if k != "basic_auth"}
    key = [site.fields["host"], site.port, match, "basic_auth" in route, context]
    digest = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).digest()
    return "pool_" + str(1 + int.from_bytes(digest[:16], "big"))


def proxy_targets(site, node, args, protected):
    """Reject malformed or ambiguous protected endpoints at the offending token."""
    trace = site.trace
    parse = business_origin if protected else origin
    targets = [parse(x) for x in args]
    if protected:
        unique = set()
        for i, target in enumerate(targets):
            if not target or target.lower() in unique or i >= 256:
                token = node.tokens[i + 1]
                fid = "P21" if "{" in token.value else "P01"
                trace.fail(node, "session_proxy", [fid], at=token)
                return None
            unique.add(target.lower())
    if (
        1 <= len(args) <= 256
        and None not in targets
        and len(set(targets)) == len(targets)
    ):
        return targets
    fid = (
        "P21"
        if any("{" in a or a.startswith("unix/") for a in args)
        else "T01"
        if any(a.startswith("https:") for a in args)
        else "P01"
    )
    for opt in node.children or []:
        reject(trace, opt)
    trace.fail(
        node,
        "upstream",
        ["P20"]
        if any(words(n)[0] == "dynamic" for n in node.children or [])
        else [fid],
    )
    return None


def proxy(site, node, args, route, table, *, protected_match=None):
    trace = site.trace
    protected = protected_match is not None
    targets = proxy_targets(site, node, args, protected)
    if not targets:
        return
    h2c = any(t.startswith("h2c:") for t in targets)
    pool = {"targets": targets}
    pool_name = (
        protected_pool_name(site, protected_match, route)
        if protected
        else "pool_" + str(len(site.compiler.pools) + 1)
    )
    pool_key = "upstream." + pool_name + "."
    set_host = False
    seen = set()
    checks = {}
    passive = {}
    for opt in node.children or []:
        op, *a = words(opt)
        if op in PASSIVE_FIELDS and protected and "forward_auth" in route:
            if opt.children is not None:
                reject(trace, opt)
            elif op in passive:
                trace.fail(opt, "duplicate_passive_option", ["P17"])
            else:
                passive[op] = opt
            continue
        if op in PROBE_OPTIONS:
            if h2c or (opt.children is not None and op != "health_headers"):
                reject_probe(trace, opt, "probe_context")
            elif op in checks:
                reject_probe(trace, opt, "duplicate_probe_option")
            else:
                checks[op] = opt
            continue
        if protected and op != "lb_policy":
            # This is a closed profile. Never pass protected requests through
            # the general Host, header_up/down or transport handlers below.
            if op in ("header_up", "header_down"):
                if (
                    "basic_auth" in route
                    and op == "header_up"
                    and opt.children is None
                    and a
                    and a[0].lower() == USER_HEADER.lower()
                ):
                    identity(site, opt, a, route, table)
                else:
                    trace.fail(
                        opt,
                        "session_proxy",
                        [
                            "A03" if "forward_auth" in route else "A02",
                            "H02" if op == "header_up" else "H03",
                            "P01",
                        ],
                    )
            else:
                reject(trace, opt)
            continue
        if opt.children is not None:
            reject(trace, opt)
            continue
        if op not in ("header_up", "header_down") and op in seen:
            trace.fail(opt, "scope", code="duplicate_option")
            continue
        seen.add(op)
        if op in ("header_up", "header_down"):
            up = op == "header_up"
            if (
                up
                and len(a) == 2
                and a[0].lower() == "host"
                and a[1] == "{upstream_hostport}"
                and not set_host
            ):
                set_host = True
                trace.note(opt, ["H02", "P02"], targets=[table + ".preserve_host"])
            elif up and a and a[0].lower() == USER_HEADER.lower():
                identity(site, opt, a, route, table)
            elif (
                up
                and [word.lower() for word in a] == ["-authorization"]
                and "basic_auth" not in route
                and not removed(route, "Authorization")
            ):
                route.setdefault("remove_request_headers", []).append("Authorization")
                trace.note(opt, ["H02"], targets=[table + ".remove_request_headers"])
            elif (
                up
                and a
                and a[0].lower() == "-" + USER_HEADER.lower()
                and "user_header" in route.get("basic_auth", {})
            ):
                trace.fail(opt, "auth_identity", ["A02", "H02"])
            elif key := edit(route, a, "request" if up else "response"):
                trace.note(opt, ["H02" if up else "H03"], targets=[table + "." + key])
            else:
                trace.fail(opt, "header", ["H02" if up else "H03"])
        elif (
            op == "lb_policy"
            and len(a) == 1
            and (
                a[0] == "round_robin"
                or (protected and "forward_auth" in route and a[0] in BALANCES)
            )
        ):
            pool["balance"] = a[0]
            keys = [pool_key + "balance"]
            if a[0] == "least_conn":
                pool["random_ties"] = True
                keys.append(pool_key + "random_ties")
            trace.note(opt, [BALANCES[a[0]]], targets=keys)
        elif op == "stream_close_delay":
            delay = milliseconds(a[0]) if len(a) == 1 else None
            if not delay or delay != site.compiler.grace or h2c:
                trace.fail(opt, "stream_deadline", ["T12"])
            else:
                trace.note(
                    opt,
                    ["T12"],
                    targets=["server.limits.grace_s"],
                    decision="environment",
                    verify="다음 세대에서 새 연결을 열고 이전 WebSocket의 완료와 기한 종료를 대조하세요.",
                )
        elif op == "lb_policy":
            ids = {
                **BALANCES,
                "random_choose": "P09",
                "ip_hash": "P12",
                "cookie": "P14",
            }
            trace.fail(
                opt,
                "balance" if protected else "upstream",
                [ids[a[0]]] if a and a[0] in ids else [],
            )
        else:
            reject(trace, opt)
    defaults = (
        probes(trace, checks, pool, pool_key, site.compiler.probe_counting)
        if checks
        else {}
    )
    defaults.update(passive_window(trace, passive, pool, pool_key))
    if protected and any(
        n.start not in trace.entries or incompatible(trace.entries[n.start])
        for n in walk(node.children or [])
    ):
        # Don't advertise an invented fallback policy for a rejected block.
        trace.fail(node, "session_proxy", ["P01"], code="blocked_pool")
        return
    if protected and (len(targets) > 1 or len(pool) > 1):
        if "basic_auth" in route and (pool.get("balance") != "round_robin" or checks):
            trace.fail(node, "session_basic", ["A02", "P06"])
            return
        if "balance" not in pool:
            pool["balance"] = "random"
            defaults["balance"] = "lb_policy"
        pool.update(passive_health=False, retries=0)
        defaults["retries"] = "lb_retries"
        if not passive:
            defaults["passive_health"] = "fail_duration"
    if (
        h2c
        and (not set_host or len(targets) != 1 or len(pool) > 1)
        or (len(targets) > 1 and "balance" not in pool)
    ):
        trace.fail(node, "upstream", ["T11"] if h2c else ["P01"])
        return
    route["preserve_host"] = not set_host
    ids = ["T11" if h2c else "P01", "P02" if set_host else "P03"]
    if len(pool) > 1 or len(targets) > 1:
        if pool_name in site.compiler.pools:
            trace.fail(node, "scope", ["R03"], code="duplicate_branch")
            return
        route["upstream"] = pool_name
        site.compiler.pools[pool_name] = pool, defaults
        keys = [table + ".upstream", pool_key + "targets"]
        if protected:
            ids.extend([BALANCES[pool["balance"]], "P17", "P19"])
            keys.extend(
                [
                    table + ".preserve_host",
                    pool_key + "balance",
                    pool_key + "passive_health",
                    pool_key + "retries",
                ]
            )
        trace.note(node, ids, targets=keys)
        # Never advertise inferred 1/1 defaults from a malformed block.
        if "health_path" in pool and not any(
            n.start not in trace.entries or incompatible(trace.entries[n.start])
            for n in walk([node])
        ):
            item = trace.entries[node.start]
            trace.report["probe_pools"].append(
                {
                    "pool": pool_name,
                    "site": item["site"],
                    "path": item["path"],
                    "line": item["location"]["line"],
                    "column": item["location"]["column"],
                    "targets": len(targets),
                    "passes": pool.get("health_passes", 1),
                    "fails": pool.get("health_fails", 1),
                }
            )
    else:
        route["proxy"] = targets[0]
        trace.note(
            node,
            ids,
            verify=SINGLE_VERIFY if protected else None,
            targets=[table + ".proxy", table + ".preserve_host"]
            if protected
            else [table + ".proxy"],
        )


def literal(value):
    if isinstance(value, dict):
        return (
            "{ "
            + ", ".join(literal(k) + " = " + literal(v) for k, v in value.items())
            + " }"
        )
    if isinstance(value, list) and any(isinstance(v, dict) for v in value):
        return "[" + ", ".join(literal(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def serialize(server, pools, sites):
    lines = []

    def table(name, fields, defaults=None):
        lines.append(name)
        for key, value in fields.items():
            line = f"{key} = {literal(value)}"
            if defaults and key in defaults:
                line += f"  # Caddy 2.11.9 default ({defaults[key]})"
            lines.append(line)
        lines.append("")

    table("[server]", server)
    for name, (pool, defaults) in pools.items():
        table(f"[upstream.{name}]", pool, defaults)
    for site, routes in sites:
        table("[[site]]", site)
        for route in routes:
            table("[[site.route]]", route)
    text = "\n".join(lines)
    tomllib.loads(text)
    return text
