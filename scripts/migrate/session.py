"""A03. Prove an entire session-gated proxy chain before lowering any route.

The general directive sorter cannot prove the input to a delegated decision.
Only a literal route establishes that credentials are still present for the
check and gone before the sole business proxy.
"""

import re

from . import auth
from .actions import address, origin, respond, safe_path, words
from .routes import link_sources

FIELDS = {
    "remote-user": "Remote-User",
    "x-authenticated-user": "X-Authenticated-User",
    "remote-groups": "Remote-Groups",
    "x-authenticated-groups": "X-Authenticated-Groups",
}
CREDENTIALS = ("Authorization", "Cookie")
INPUTS = [
    "Host",
    "Authorization",
    "Cookie",
    "X-Forwarded-Method",
    "X-Forwarded-Uri",
    "X-Forwarded-Host",
    "X-Forwarded-Proto",
    "X-Forwarded-For",
]
LIMITS = [
    "인증 시점의 쿼리를 검증 GET에도 보냅니다. 나열된 필드 밖의 헤더에 의존하면 전환하지 마세요.",
    "2xx는 신원 필드가 없어도 승인입니다. 비어 있거나 누락된 값은 전달하지 않습니다.",
    "클라이언트와 응답의 예약 신원 필드 및 밑줄 별칭을 제거합니다. 중복·잘못된 신원 값은 거절합니다.",
    "인증 요청 기본 5초·동시 128건, 응답 본문 64 KiB. 사용자 256·그룹 1,024·합계 1,152바이트 이내 단일 출력 가능 ASCII 값만 지원합니다.",
]


def contains_session(rows):
    """Do not interpret account names or header names as handler directives."""
    for row in rows:
        op = words(row)[0]
        if op == "forward_auth" or (
            op in ("route", "handle", "handle_path")
            and contains_session(row.children or [])
        ):
            return True
    return False


def copy_fields(t, node, key):
    pairs = {}
    roles = set()
    if node.children is None:
        rows = [(node, tok) for tok in node.tokens[1:]]
    elif len(node.tokens) == 1:
        rows = []
        for child in node.children:
            if len(child.tokens) != 1 or child.children is not None:
                t.fail(child, "session_copy", ["A03", "H02"])
                return None
            rows.append((child, child.tokens[0]))
    else:
        rows = []
    if not 1 <= len(rows) <= 2:
        t.fail(node, "session_copy", ["A03", "H02"])
        return None
    for row, tok in rows:
        left, sep, right = tok.value.lower().partition(">")
        src, dst = FIELDS.get(left), FIELDS.get(right if sep else left)
        role = left.rpartition("-")[2]
        if (
            not src
            or not dst
            or dst.lower().rpartition("-")[2] != role
            or role in roles
        ):
            t.fail(row, "session_copy", ["A03", "H02"], at=tok)
            return None
        roles.add(role)
        pairs[src] = dst
        t.note(row, ["A03", "H02"], targets=[key + ".copy_headers"])
    if "user" not in roles:
        t.fail(node, "session_copy", ["A03", "H02"])
        return None
    t.note(node, ["A03", "H02"], targets=[key + ".copy_headers"])
    return pairs


def verify_policy(site, node, key):
    t = site.trace
    args = words(node)[1:]
    host = args[0].removeprefix("http://") if len(args) == 1 else ""
    if not address(host, True) or host.endswith(":443"):
        t.fail(node, "session_target", ["A03"], at=node.tokens[1] if args else None)
        return None
    path = None
    pairs = None
    for opt in node.children or []:
        op = words(opt)[0]
        if op == "uri" and path is None:
            if not opt.single_value or not safe_path(opt.single_value.value):
                t.fail(opt, "session_uri", ["A03"], at=opt.single_value)
                return None
            path = opt.single_value.value
            t.note(opt, ["A03"], targets=[key + ".url"])
        elif op == "copy_headers" and pairs is None:
            pairs = copy_fields(t, opt, key)
            if pairs is None:
                return None
        else:
            t.fail(opt, "session_option", ["A03"])
            return None
    if path is None:
        t.fail(node, "session_uri", ["A03"])
        return None
    config = {"url": "http://" + host + path, "strip_credentials": True}
    if pairs:
        config["copy_headers"] = pairs
    choice = site.compiler.auth_input
    if choice == "session":
        t.note(
            node,
            ["A03"],
            decision="policy",
            code="session_input",
            targets=[key],
            verify="승인된 POST가 인증 GET 뒤 원점에 한 번, 거절·장애 시 0번 도달하는지 대조하세요.",
        )
    else:
        t.fail(node, "session_input", ["A03"])
    t.entries[node.start]["forward_auth"] = {
        "auth_input": choice,
        "method": "GET",
        "inputs": INPUTS,
        "copy_headers": pairs or {},
        "strip_after_approval": list(CREDENTIALS),
        "limits": LIMITS,
    }
    return config


def public(site, wrapper, table):
    t = site.trace
    rows = wrapper.children or []
    if len(rows) == 1 and words(rows[0])[0] == "respond":
        node = rows[0]
        args = words(node)[1:]
        result = respond(args)
        if (
            node.children is not None
            or not result
            or args[0].startswith(("/", "@", "*"))
        ):
            t.fail(node, "session_public", ["R03", "H06"])
            return None
        t.note(node, ["H06"], targets=[table + ".respond"])
        return result

    if (
        len(rows) != 1
        or words(rows[0])[0] != "reverse_proxy"
        or len(rows[0].tokens) != 2
        or not (target := origin(rows[0].tokens[1].value))
        or not target.startswith("http://")
    ):
        t.fail(wrapper, "session_public", ["A03", "R03"])
        return None
    proxy = rows[0]
    pending = {"-" + c.lower() for c in (*CREDENTIALS, *FIELDS)}
    for opt in proxy.children or []:
        if (
            words(opt)[0] != "header_up"
            or not opt.single_value
            or opt.single_value.value.lower() not in pending
        ):
            t.fail(opt, "session_public", ["A03", "H02"])
            return None
        name = opt.single_value.value.lower()
        pending.remove(name)
        if name[1:] in FIELDS:
            t.note(
                opt,
                ["A03", "H02"],
                decision="environment",
                targets=[site.table],
                reason="외부 인증을 사용하는 사이트의 모든 프록시에서 예약 신원 필드와 별칭을 제거합니다.",
            )
        else:
            t.note(opt, ["H02"], targets=[table + ".remove_request_headers"])
    if pending:
        t.fail(proxy, "session_public", ["A03", "H02"])
        return None
    t.note(proxy, ["P01", "P03"], targets=[table + ".proxy", table + ".preserve_host"])
    return {
        "proxy": target,
        "preserve_host": True,
        "remove_request_headers": list(CREDENTIALS),
    }


def credentials(t, edits, targets, ids):
    pending = {"-" + c.lower() for c in CREDENTIALS}
    for edit in edits:
        if (
            words(edit)[0] != "request_header"
            or not edit.single_value
            or edit.single_value.value.lower() not in pending
        ):
            t.fail(edit, "session_strip", ids)
            return False
        key = edit.single_value.value.lower()
        pending.remove(key)
        t.note(edit, ids, targets=[targets[key]])
    return not pending


def basic(site, wrapper, table):
    """One separate, terminal Basic policy. Never chain it with forward_auth."""
    t = site.trace
    rows = wrapper.children
    if len(rows) != 4 or words(rows[-1])[0] != "reverse_proxy":
        t.fail(wrapper, "session_basic", ["R02", "A02"])
        return None
    node, *edits, proxy = rows
    route = {}
    auth.policy(site, node, route)
    if not (policy := route.get("basic_auth")):
        return None
    ids = [*t.entries[node.start]["feature_ids"], "H01"]
    targets = {
        "-authorization": table + ".basic_auth",
        "-cookie": table + ".remove_request_headers",
    }
    if not credentials(t, edits, targets, ids):
        return None
    dest = origin(proxy.tokens[1].value) if len(proxy.tokens) == 2 else None
    if not dest or not dest.startswith("http://") or len(proxy.children or []) != 1:
        t.fail(proxy, "session_basic", ["A02", "H02"])
        return None
    edit = proxy.children[0]
    if (
        edit.children is not None
        or words(edit)[0] != "header_up"
        or len(edit.tokens) != 3
        or edit.tokens[1].value.lower() != auth.USER_HEADER.lower()
    ):
        t.fail(edit, "session_basic", ["H02", "A02"])
        return None
    auth.identity(site, edit, words(edit)[1:], route, table)
    if "user_header" not in policy:
        return None
    site.compiler.expanded_users += len(policy["users"])
    link_sources(t, [node], table)
    t.note(proxy, ["P01", "P03"], targets=[table + ".proxy", table + ".preserve_host"])
    auth.describe(site, proxy, route, True)
    return route | {
        "proxy": dest,
        "preserve_host": True,
        "remove_request_headers": ["Cookie"],
    }


def fixed_query(query):
    # The adapter's buildQueryString omits empty keys and a trailing '='.
    # Keep only representations passed through byte-for-byte, including the
    # entirely empty string which clears the query.
    if query.endswith("="):
        return False
    for pair in query.split("&") if query else ():
        key, _, value = pair.partition("=")
        if not re.fullmatch(r"[a-zA-Z0-9_.~-]+", key) or not re.fullmatch(
            r"(?:[a-zA-Z0-9_.+~-]|%[0-9a-fA-F]{2})*", value
        ):
            return False
    return True


def transformation(t, edit, match, table, before):
    op, *args = words(edit)
    result = {}
    if op == "uri":
        if (
            edit.children is not None
            or before
            or not match.get("path_prefix")
            or args != ["strip_prefix", match["path_prefix"]]
        ):
            t.fail(edit, "session_rewrite", ["U04"])
            return None
        result["strip_prefix"] = True
        ids = ["U04"]
    else:
        path, sep, query = args[-1].partition("?") if args else ("", "", "")
        if (
            edit.children is not None
            or len(args) != 2
            or args[0] != "*"
            or not safe_path(path)
            or not fixed_query(query)
        ):
            t.fail(edit, "session_rewrite", ["U03"])
            return None
        result["rewrite"] = path
        if sep:
            result["rewrite_query"] = query
        if before:
            result["rewrite_before_auth"] = True
        ids = ["U03"]
    t.note(edit, ids, targets=[table + "." + key for key in result])
    return result


def protected(site, wrapper, table, match, strip):
    t = site.trace
    rows = wrapper.children or []
    if words(wrapper) != ["route"] or not rows:
        t.fail(wrapper, "session_scope", ["A03", "R02"])
        return None
    t.note(wrapper, ["R02"], targets=[table])
    if not strip and words(rows[0])[0] == "basic_auth":
        return basic(site, wrapper, table)
    transforms = [n for n in rows if words(n)[0] in ("rewrite", "uri")]
    if len(transforms) + strip > 1:
        t.fail(transforms[-1], "session_rewrite", ["R05", "U03"])
        return None
    result = {"strip_prefix": True, "rewrite_before_auth": True} if strip else {}
    if transforms:
        edit = transforms[0]
        before = edit is rows[0]
        if not before and (len(rows) < 2 or edit is not rows[-2]):
            t.fail(edit, "session_rewrite", ["R05", "U03"])
            return None
        result = transformation(t, edit, match, table, before)
        if result is None:
            return None
        rows = [row for row in rows if row is not edit]
    if not rows or words(rows[0])[0] != "forward_auth":
        t.fail(rows[0] if rows else wrapper, "session_scope", ["A03", "R02"])
        return None
    if len(rows) != 4 or words(rows[-1])[0] != "reverse_proxy":
        unexpected = next(
            (
                n
                for n in rows[1:]
                if words(n)[0] not in ("request_header", "reverse_proxy")
            ),
            rows[-1],
        )
        t.fail(unexpected, "session_strip", ["A03", "H01"])
        return None
    policy, *edits, proxy = rows
    key = table + ".forward_auth"
    if not credentials(
        t,
        edits,
        {"-" + c.lower(): key + ".strip_credentials" for c in CREDENTIALS},
        ["A03", "H01"],
    ):
        return None
    config = verify_policy(site, policy, key)
    if not config:
        return None
    target = origin(proxy.tokens[1].value) if len(proxy.tokens) == 2 else None
    if (
        not target
        or not target.startswith("http://")
        or proxy.children is not None
        or config["url"].startswith(target + "/")
    ):
        t.fail((proxy.children or [proxy])[0], "session_proxy", ["A03", "H02", "P01"])
        return None
    t.note(proxy, ["P01", "P03"], targets=[table + ".proxy", table + ".preserve_host"])
    return result | {"proxy": target, "preserve_host": True, "forward_auth": config}
