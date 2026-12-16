"""Closed Basic-auth profile. Validate formats, never verify credentials here."""

import base64
import re

from .report import BLOCK

USER_HEADER = "X-Authenticated-User"
IDENTITY = "{http.auth.user.id}"
B64 = "./ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
MAX_USERS = 256
MAX_EXPANDED = 4096


def bcrypt(value):
    # Unpadded bcrypt base64: 16-byte salt and 23-byte result. Reject unused
    # nonzero bits instead of silently changing the Caddyfile hash.
    m = re.fullmatch(
        r"\$2[aby]\$(0[4-9]|1[0-4])\$([./A-Za-z0-9]{22})([./A-Za-z0-9]{31})", value
    )
    return bool(m and B64.index(m[2][-1]) % 16 == 0 and B64.index(m[3][-1]) % 4 == 0)


def argon2id(value):
    m = re.fullmatch(
        r"\$argon2id\$v=19\$m=([1-9][0-9]{0,4}),t=([1-9][0-9]?),p=([1-8])\$([a-zA-Z0-9+/]{11,64})\$([a-zA-Z0-9+/]{22,86})",
        value,
    )
    if not m or not (8192 <= int(m[1]) <= 65536 and int(m[2]) <= 10):
        return False
    for part in (m[4], m[5]):
        try:
            data = base64.b64decode(part + "=" * (-len(part) % 4), validate=True)
        except ValueError:
            return False
        if base64.b64encode(data).decode().rstrip("=") != part:
            return False
    return True


def policy(site, node, attrs):
    t = site.trace
    args = [tok.value for tok in node.tokens[1:]]
    accounts = node.children or []
    algo = args[0] if args else "bcrypt"
    realm = args[1] if len(args) == 2 else "restricted"
    ids = ["A01"] if algo == "argon2id" and len(accounts) == 1 else ["A02"]
    if not site.tls:
        # Keep the historical HTTP denial even for syntactically invalid hashes.
        t.fail(node, "auth_tls", ids, code="auth")
        return
    if "basic_auth" in attrs or site.auth_node is not None:
        t.fail(node, "auth", ids, code="multiple_auth")
        return
    if algo not in ("bcrypt", "argon2id") or len(args) > 2:
        t.fail(node, "auth_algorithm", ids, at=node.tokens[1])
        return
    if not re.fullmatch("[A-Za-z0-9_.@+ -]{1,128}", realm) or realm.strip() != realm:
        t.fail(node, "auth_realm", ids, at=node.tokens[2])
        return
    if not 1 <= len(accounts) <= MAX_USERS:
        t.fail(node, "auth_count", ids)
        return
    validator = bcrypt if algo == "bcrypt" else argon2id
    users = {}
    for i, row in enumerate(accounts, 1):
        name = row.tokens[0].value
        if row.children is not None or len(row.tokens) != 2:
            t.fail(row, "auth_account", ids)
        elif not re.fullmatch("[A-Za-z0-9_.@+-]{1,128}", name):
            t.fail(row, "auth_name", ids, at=row.tokens[0])
        elif name in users:
            t.fail(row, "auth_duplicate", ids, at=row.tokens[0])
        elif not validator(row.tokens[1].value):
            t.fail(row, "auth_hash", ids, at=row.tokens[1])
        else:
            users[name] = row.tokens[1].value
            t.note(
                row,
                ids,
                code="auth_account",
                reason="계정 이름과 해시 형식·비용을 검사했습니다. 로그인 성공은 실제 요청으로 확인하세요.",
            )
        t.entries[row.start]["account_index"] = i
    if len(users) != len(accounts):
        t.fail(node, "auth_account", ids)
        return
    site.auth_node = node
    t.note(
        node,
        ids,
        code="basic_auth",
        verify="각 계정의 승인과 401 챌린지, 거절 시 원점 수신 0건을 확인하세요.",
    )
    attrs["basic_auth"] = {
        "algorithm": algo,
        "realm": realm,
        "users": [{"user": name, "hash": h} for name, h in users.items()],
    }


def identity(site, node, args, route, table):
    """Consume the sole accepted placeholder only as an entire header_up value."""
    t = site.trace
    basic = route.get("basic_auth")
    ids = ["A02", "H02"]
    if (
        not basic
        or len(args) != 2
        or args[1] != IDENTITY
        or "user_header" in basic
        or removed(route, USER_HEADER)
    ):
        t.fail(node, "auth_identity", ids)
        return
    basic["user_header"] = USER_HEADER
    t.note(
        node,
        ids,
        code="auth_identity",
        targets=[table + ".basic_auth.user_header"],
        reason="인증으로 확인한 사용자 ID 한 개만 원점의 전용 헤더에 씁니다.",
    )


def removed(route, name):
    return any(
        key.lower() == name.lower() for key in route.get("remove_request_headers", ())
    )


def describe(site, node, route, stripped):
    """Public report fields are allowlisted, including the realm's source only."""
    auth = route["basic_auth"]
    args = len(site.auth_node.tokens) - 1
    entry = site.trace.entries[node.start]
    if "user_header" not in auth and not removed(route, USER_HEADER):
        entry["verify"] += (
            " Kubio는 클라이언트가 보낸 X-Authenticated-User를 제거합니다. 원점이 이 입력에 의존하지 않는지 확인하세요."
        )
    if auth["algorithm"] == "bcrypt":
        entry["verify"] += (
            " bcrypt 비밀번호가 72바이트를 초과하면 Kubio는 거절합니다. 원래 길이는 해시로 알 수 없으므로 전환 전에 계정별 로그인을 확인하세요."
        )
    entry["auth"] = {
        "algorithm": auth["algorithm"],
        "algorithm_source": "explicit" if args else "caddy_default",
        "realm_source": "explicit" if args == 2 else "caddy_default",
        "account_count": len(auth["users"]),
        "authorization_removed": stripped,
        "user_header": "user_header" in auth,
    }


def mixed_shape(nodes, routes):
    # Two exclusive, terminal handles. No rewrites, ORs, nested conditions
    # or implicit catch-all. The server rejects non-ASCII paths in this mode.
    if (
        len(nodes) == 1
        and nodes[0].tokens[0].value == "route"
        and len(nodes[0].tokens) == 1
    ):
        nodes = nodes[0].children or []
    if (
        len(nodes) != 2
        or len(routes) != 2
        or any(n.tokens[0].value != "handle" for n in nodes)
    ):
        return False
    if sorted(len(n.tokens) for n in nodes) != [1, 2]:
        return False
    if any(len(n.tokens) == 2 and not n.tokens[1].value.startswith("/") for n in nodes):
        return False
    if not ("path" in routes[0] or "path_prefix" in routes[0]):
        return False
    for route in routes:
        if "proxy" not in route or "rewrite" in route or "strip_prefix" in route:
            return False
        if "basic_auth" not in route and not (
            removed(route, USER_HEADER) and removed(route, "Authorization")
        ):
            return False
    return True


def boundaries(site, nodes):
    """Prove the protection boundary before materializing any output."""
    if site.auth_node is None:
        return
    t = site.trace
    parent = site.auth_node
    row = t.entries[parent.start]
    policies = [route["basic_auth"] for route in site.routes if "basic_auth" in route]
    mixed = len(policies) != len(site.routes)
    if not policies or (mixed and not mixed_shape(nodes, site.routes)):
        t.fail(
            site.node, "auth_boundary", row["feature_ids"], code="mixed_authentication"
        )
        return
    for route in site.routes:
        if not (basic := route.get("basic_auth")):
            continue
        # Preserve the exact legacy A01 representation for existing streams.
        if (
            not mixed
            and basic["algorithm"] == "argon2id"
            and basic["realm"] == "kubio"
            and len(basic["users"]) == 1
            and "user_header" not in basic
        ):
            route["basic_auth"] = basic["users"][0]
    if row["decision"] not in BLOCK:
        row["reason"] += ". " + str(len(policies)) + "개 경로에 정책을 적용합니다."
