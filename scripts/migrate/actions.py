"""Terminal actions and fixed HTTP transformations supported by the migration profile."""

import ipaddress
import json
import re
import tomllib
from pathlib import Path

from .parser import walk

BLOCKED = {
    "import": ("expansion", "S06"),
    "invoke": ("expansion", "S07"),
    "forward_auth": ("auth", "A03"),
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
    "health_timeout": ("probe_deadline", "P16"),
    "log": ("unknown", "O01"),
    "abort": ("unknown", "H07"),
}


def words(n):
    return [t.value for t in n.tokens]


def reject(trace, node):
    for child in walk([node]):
        directive = words(child)[0]
        spec = BLOCKED.get(directive)
        if spec:
            trace.fail(child, spec[0], [spec[1]])
        else:
            trace.fail(
                child,
                "unknown" if child is node else "unsupported_child",
                code="unknown_directive" if child is node else "unsupported_child",
            )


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


def milliseconds(value):
    match = re.fullmatch(r"([1-9][0-9]{0,6})(ms|s|m)", value)
    if match:
        t = int(match[1]) * {"ms": 1, "s": 1000, "m": 60000}[match[2]]
        return t if t <= 86400000 else None
    return None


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


def proxy(site, node, args, route, table):
    trace = site.trace
    targets = [origin(x) for x in args]
    if (
        not 1 <= len(args) <= 256
        or None in targets
        or len(set(targets)) != len(targets)
    ):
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
        return
    h2c = any(t.startswith("h2c:") for t in targets)
    pool = {"targets": targets}
    pool_name = "pool_" + str(len(site.compiler.pools) + 1)
    pool_key = "upstream." + pool_name + "."
    set_host = False
    seen = set()
    for opt in node.children or []:
        op, *a = words(opt)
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
            elif key := edit(route, a, "request" if up else "response"):
                trace.note(opt, ["H02" if up else "H03"], targets=[table + "." + key])
            else:
                trace.fail(opt, "header", ["H02" if up else "H03"])
        elif op == "lb_policy" and a == ["round_robin"]:
            pool["balance"] = "round_robin"
            trace.note(opt, ["P06"], targets=[pool_key + "balance"])
        elif op == "health_uri" and len(a) == 1 and safe_path(a[0]):
            pool["health_path"] = a[0]
            trace.note(
                opt, ["P15"], targets=[pool_key + "health_path"], decision="environment"
            )
        elif (
            op == "health_interval"
            and len(a) == 1
            and (interval := milliseconds(a[0]))
            and interval <= 3600000
        ):
            pool["health_interval_ms"] = interval
            trace.note(opt, ["P15"], targets=[pool_key + "health_interval_ms"])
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
        elif op == "health_timeout":
            trace.fail(opt, "probe_deadline", ["P16"])
        elif op == "lb_policy":
            ids = {
                "least_conn": "P07",
                "random": "P08",
                "random_choose": "P09",
                "first": "P11",
                "ip_hash": "P12",
                "cookie": "P14",
            }
            trace.fail(opt, "upstream", [ids[a[0]]] if a and a[0] in ids else [])
        else:
            reject(trace, opt)
    if (
        h2c
        and (not set_host or len(targets) != 1 or len(pool) > 1)
        or (len(targets) > 1 and "balance" not in pool)
        or ("health_interval_ms" in pool and "health_path" not in pool)
    ):
        trace.fail(node, "upstream", ["T11"] if h2c else ["P01"])
        return
    route["preserve_host"] = not set_host
    ids = ["T11" if h2c else "P01", "P02" if set_host else "P03"]
    if len(pool) > 1 or len(targets) > 1:
        route["upstream"] = pool_name
        site.compiler.pools[pool_name] = pool
        trace.note(node, ids, targets=[table + ".upstream", pool_key + "targets"])
    else:
        route["proxy"] = targets[0]
        trace.note(node, ids, targets=[table + ".proxy"])


def literal(value):
    if isinstance(value, dict):
        return (
            "{ "
            + ", ".join(literal(k) + " = " + literal(v) for k, v in value.items())
            + " }"
        )
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def serialize(server, pools, sites):
    lines = []

    def table(name, fields):
        lines.append(name)
        lines.extend(f"{k} = {literal(v)}" for k, v in fields.items())
        lines.append("")

    table("[server]", server)
    for name, pool in pools.items():
        table(f"[upstream.{name}]", pool)
    for site, routes in sites:
        table("[[site]]", site)
        for route in routes:
            table("[[site.route]]", route)
    text = "\n".join(lines)
    tomllib.loads(text)
    return text
