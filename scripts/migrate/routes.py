"""Lower a bounded set of terminal branches to Kubio's first-match routing."""

import base64
import json
import re
from copy import deepcopy
from itertools import groupby

from .actions import (
    BLOCKED,
    PROBE_OPTIONS,
    edit,
    fixed,
    proxy,
    redirect,
    reject,
    reject_probe,
    respond,
    safe_path,
    words,
)
from .report import label

# Only terminal dispatch can be flattened. A middleware after a conditional
# branch would need a second pass over requests and is deliberately refused.
ORDER = (
    "header",
    "redir",
    "rewrite",
    "try_files",
    "basic_auth",
    "request_header",
    "handle",
    "route",
    "respond",
    "reverse_proxy",
    "file_server",
)
PREFIX = ("basic_auth", "request_header", "rewrite", "try_files", "header")


def path_match(value):
    descendants = value.endswith("/*")
    path = value[:-2] if descendants else value
    if not safe_path(path) or (descendants and path.endswith("/")):
        return None
    return (
        {"path_prefix": path, "descendants_only": True}
        if descendants
        else {"path": path}
    ) | {"path_ascii_case_insensitive": True}


def display(match):
    return (
        match["path_prefix"] + "/*"
        if "path_prefix" in match
        else match.get("path", "*")
    )


def match_ids(match):
    if "path_prefix" in match:
        return ["M03", "M04"]
    if "path" in match:
        return ["M02", "M04"]
    return [] if match else ["M22"]


def matcher(site, node):
    trace = site.trace
    name, *args = words(node)
    if args and args[0] in PROBE_OPTIONS:
        reject_probe(trace, node, "probe_context", directive=node.tokens[1])
        return
    if args and args[0] in BLOCKED:
        reason, fid = BLOCKED[args[0]]
        trace.fail(node, reason, [fid], at=node.tokens[1])
        return
    if (
        not re.fullmatch("@[A-Za-z0-9_-]+", name)
        or args
        or not node.children
        or name in site.named
    ):
        trace.fail(node, "match", ["M09"], code="named_matcher")
        return
    fields = {}
    site.named[name] = (fields, node)
    for line in node.children:
        key, *v = words(line)
        if line.children is not None:
            reject(trace, line)
            continue
        if key == "path" and len(v) == 1 and (p := path_match(v[0])):
            attr, ids = p, match_ids(p)
        elif (
            key == "method"
            and len(v) == 1
            and v[0] in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
        ):
            attr, ids = {"method": v[0]}, ["M06"]
        elif (
            key == "header"
            and len(v) == 2
            and re.fullmatch("[A-Za-z0-9-]+", v[0])
            and v[0].lower() not in ("host", "authorization", "cookie")
            and v[1]
            and fixed(v[1])
            and "*" not in v[1]
        ):
            attr, ids = {"headers": {v[0]: v[1]}}, ["M07"]
        elif (
            key == "query"
            and len(v) == 1
            and re.fullmatch(r"[A-Za-z0-9_.~-]+=[A-Za-z0-9_.~-]+", v[0])
        ):
            attr, ids = {"query": dict([v[0].split("=", 1)])}, ["M08"]
        elif key in ("path", "method", "query", "header"):
            trace.fail(
                line,
                "match",
                [
                    {"path": "M05", "method": "M06", "query": "M08", "header": "M07"}[
                        key
                    ]
                ],
            )
            continue
        else:
            reject(trace, line)
            continue
        if fields.keys() & attr.keys():
            trace.fail(line, "match", ids, code="duplicate_matcher")
            continue
        fields.update(attr)
        trace.note(line, ids)
    path = display(fields)
    trace.scope(node, path)
    trace.note(node, ["M09"])
    for line in node.children:
        trace.entries[line.start]["path"] = label(path)


def auth(node):
    if (
        words(node) != ["basic_auth", "argon2id", "kubio"]
        or len(node.children or []) != 1
    ):
        return None
    user = node.children[0]
    if user.children is not None or len(user.tokens) != 2:
        return None
    name, phc = words(user)
    if not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}", name):
        return None
    m = re.fullmatch(
        r"\$argon2id\$v=19\$m=([1-9][0-9]{0,4}),t=([1-9][0-9]?),p=([1-8])\$([a-zA-Z0-9+/]{11,64})\$([a-zA-Z0-9+/]{22,86})",
        phc,
    )
    if not m or not (8192 <= int(m[1]) <= 65536 and int(m[2]) <= 10):
        return None
    for part in (m[4], m[5]):
        try:
            data = base64.b64decode(part + "=" * (-len(part) % 4), validate=True)
        except ValueError:
            return None
        if base64.b64encode(data).decode().rstrip("=") != part:
            return None
    return {"user": name, "hash": phc}


def rank(row):
    name = words(row[0])[0]
    return ORDER.index("handle" if name == "handle_path" else name)


def ordered(rows):
    # Never sort across a non-path matcher. A named AND condition may only
    # commute with disjoint paths. The order in route is handled by the caller.
    for _, group in groupby(sorted(rows, key=rank), rank):
        group = list(group)
        conditions = [r for r in group if r[1]]
        for has_path, run in groupby(
            conditions, lambda r: "path" in r[1] or "path_prefix" in r[1]
        ):
            if has_path:
                yield from sorted(
                    run,
                    key=lambda r: (
                        -len(display(r[1]).removesuffix("*")),
                        display(r[1]).removesuffix("*"),
                        "path_prefix" in r[1],
                    ),
                )
            else:
                yield from run
        yield from (r for r in group if not r[1])


def split(site, n):
    op, *args = words(n)
    named = None
    condition = {}
    if op not in PREFIX and args and (args[0].startswith(("/", "@")) or args[0] == "*"):
        raw = args.pop(0)
        if raw.startswith("@"):
            if raw not in site.named:
                site.trace.fail(
                    n, "match", ["M09"], code="unknown_matcher", at=n.tokens[1]
                )
                return None
            condition, named = site.named[raw]
            if not condition:
                site.trace.fail(n, "match", ["M09"])
        elif raw != "*":
            condition = path_match(raw)
            if not condition:
                site.trace.fail(n, "match", ["M05"], at=n.tokens[1])
                return None
    return n, condition, args, named


def prefix(site, node, attrs):
    op, *a = words(node)
    t = site.trace
    if op == "basic_auth":
        value = auth(node)
        if not site.tls or not value or "basic_auth" in attrs:
            multi = len(node.children or []) > 1
            t.fail(node, "auth", ["A02" if multi or a[:1] != ["argon2id"] else "A01"])
            return
        attrs["basic_auth"] = value
        t.note(node, ["A01"])
        t.note(node.children[0], ["A01"])
    elif op == "header":
        if a or not node.children:
            t.fail(node, "header", ["H05"])
            return
        ids = []
        for line in node.children:
            name, *values = words(line)
            if (
                line.children is not None
                or name.lower() not in ("+set-cookie", "+link")
                or len(values) != 1
                or not fixed(values[0])
            ):
                t.fail(line, "header", ["H05"])
                continue
            cookie = name.lower() == "+set-cookie"
            field = "Set-Cookie" if cookie else "Link"
            fid = "H04" if cookie else "H15"
            target = attrs.setdefault("append_response_headers", {}).setdefault(
                field, []
            )
            if len(target) >= 32:
                t.fail(line, "header", [fid])
                continue
            target.append(values[0])
            t.note(line, [fid])
            if fid not in ids:
                ids.append(fid)
        if ids:
            t.note(node, ids)
        else:
            t.fail(node, "header", ["H05"])
    elif node.children is not None:
        reject(t, node)
    elif op == "request_header":
        if (
            [v.lower() for v in a] == ["-authorization"]
            and "basic_auth" in attrs
            and "_strip" not in attrs
        ):
            attrs["_strip"] = True
        elif not edit(attrs, a, "request"):
            t.fail(node, "header", ["H01"])
            return
        t.note(node, ["H01"])
    elif op == "try_files":
        if (
            len(a) != 2
            or a[0] != "{path}"
            or not safe_path(a[1])
            or "_fallback" in attrs
        ):
            t.fail(node, "scope", ["F15"])
            return
        attrs["_fallback"] = a[1]
        t.note(node, ["F04"])
    elif op == "rewrite":
        if len(a) != 2 or a[0] != "*" or "rewrite" in attrs:
            t.fail(node, "scope", ["U03"])
            return
        path, sep, query = a[1].partition("?")
        if not safe_path(path) or (
            sep and not re.fullmatch(r"[a-zA-Z0-9_.=&~-]+", query)
        ):
            t.fail(node, "match", ["U03"])
            return
        attrs["rewrite"] = path
        if sep:
            attrs["rewrite_query"] = query
        t.note(node, ["U03"])


def terminal(site, node, args, attrs, table):
    op = words(node)[0]
    t = site.trace
    if op != "reverse_proxy" and node.children is not None:
        reject(t, node)
        return
    # Kubio returns a failed challenge before response header edits. Caddy may
    # apply an outer header handler even to the challenge.
    if "basic_auth" in attrs and "append_response_headers" in attrs:
        t.fail(node, "header", ["A01", "H05"], code="challenge_headers")
    if "basic_auth" in attrs and (op != "reverse_proxy" or "_strip" not in attrs):
        t.fail(node, "auth", ["A01"], code="authorization_scope")
    if ("_fallback" in attrs and op != "file_server") or (
        op != "reverse_proxy"
        and any(
            k in attrs
            for k in (
                "rewrite",
                "strip_prefix",
                "request_headers",
                "remove_request_headers",
            )
        )
    ):
        t.fail(node, "scope")
    attrs.pop("_strip", None)
    if op == "reverse_proxy":
        if "strip_prefix" in attrs and "rewrite" in attrs:
            t.fail(node, "scope", ["R04", "U03"])
        proxy(site, node, args, attrs, table)
    elif op == "file_server":
        if args:
            t.fail(node, "unknown", ["F02"])
            return
        if not site.root:
            t.fail(node, "root_mapping", ["F01"], decision="mapping_required")
            return
        files = {"root": site.root}
        if "_fallback" in attrs:
            files["try_files"] = [attrs.pop("_fallback")]
        else:
            files["canonical_uris"] = True
        attrs["files"] = files
        if site.error is not None:
            attrs["errors"] = {"404": site.error}
            for src in (site.error_node, *site.error_node.children):
                t.link(src, table + ".errors.404")
        if site.root_node:
            t.link(site.root_node, table + ".files.root")
        t.note(
            node,
            ["F02"] + ([] if "try_files" in files else ["F05"]),
            targets=[table + ".files"],
            decision="mapped" if site.root_node is None else "automatic",
        )
    else:
        result = respond(args) if op == "respond" else redirect(args)
        if not result:
            t.fail(
                node,
                "syntax",
                ["H06" if op == "respond" else "U02"],
                decision="invalid" if op == "respond" else "unsupported",
            )
            return
        attrs.update(result)
        t.note(
            node,
            ["H06" if op == "respond" else "U01"],
            targets=[table + "." + k for k in result],
        )


def link_sources(t, sources, table):
    for source in sources:
        op = words(source)[0]
        arg = source.tokens[1].value if len(source.tokens) > 1 else ""
        keys = {
            "basic_auth": ["basic_auth"],
            "header": ["append_response_headers"],
            "try_files": ["files.try_files"],
            "rewrite": ["rewrite"],
            "request_header": [
                "basic_auth"
                if arg.lower() == "-authorization"
                else "remove_request_headers"
                if arg.startswith("-")
                else "request_headers"
            ],
        }.get(op, [""])
        for n in (
            source,
            *(
                (source.children or [])
                if op in ("basic_auth", "header") or op.startswith("@")
                else []
            ),
        ):
            if n.start in t.entries:
                t.link(n, *(table + "." + k if k else table for k in keys))


def dispatch(site, nodes, match=None, inherited=None, sources=(), explicit=False):
    t = site.trace
    inherited = {} if inherited is None else inherited
    rows = []
    match = match or {}
    for n in nodes:
        if words(n)[0] not in (*ORDER, "handle_path"):
            reject(t, n)
        elif (row := split(site, n)) is not None:
            rows.append(row)
    attrs = deepcopy(inherited)
    total = False
    terminal_op = None
    seen = set()
    branches = 0
    for node, condition, args, named in rows if explicit else ordered(rows):
        op = words(node)[0]
        combined = condition or match
        t.scope(node, display(combined))
        if condition:
            edited = {
                key.lower()
                for field in ("request_headers", "remove_request_headers")
                for key in attrs.get(field, ())
            }
            if any(key.lower() in edited for key in condition.get("headers", {})):
                t.fail(node, "scope", ["H01", "M07"], code="match_after_edit")
                continue
        if (match and condition) or (
            condition
            and ("rewrite" in attrs or "_fallback" in attrs or "strip_prefix" in attrs)
        ):
            t.fail(node, "scope", ["R05"])
            continue
        if total:
            # Both are terminal and unconditional. Validate even the dead alternative.
            action = respond(args) if op == "respond" else redirect(args)
            if (
                {op, terminal_op} == {"redir", "respond"}
                and node.children is None
                and not condition
                and action
            ):
                t.note(
                    node,
                    ["R02" if explicit else "R01", "H06" if op == "respond" else "U01"],
                    decision="shadowed",
                    code="terminal_precedes",
                    reason="앞선 무조건 응답에서 처리가 끝나 이 동작은 실행되지 않습니다.",
                )
            else:
                t.fail(
                    node,
                    "scope",
                    ["R02" if explicit else "R01"],
                    code="unreachable_conflict",
                )
            continue
        if op in PREFIX:
            if branches:
                t.fail(node, "scope", code="late_policy")
                continue
            if len(sources) >= 64:
                t.fail(node, "limit", code="limit_inheritance")
                continue
            prefix(site, node, attrs)
            sources = (*sources, node)
            continue
        branches += 1
        if condition:
            signature = json.dumps(condition, sort_keys=True).lower()
            if signature in seen:
                t.fail(node, "scope", code="overlap")
                continue
            seen.add(signature)
        branch_sources = sources + ((named,) if named else ())
        if op in ("handle", "handle_path", "route"):
            fid = {"handle": "R03", "handle_path": "R04", "route": "R02"}[op]
            if (
                args
                or not node.children
                or (op == "handle_path" and ("path_prefix" not in condition or named))
            ):
                t.fail(node, "scope", [fid])
                continue
            t.note(node, [fid, *match_ids(condition)])
            branch = deepcopy(attrs)
            if op == "handle_path":
                branch["strip_prefix"] = True
            if not dispatch(
                site,
                node.children,
                combined,
                branch,
                (*branch_sources, node),
                explicit=op == "route",
            ):
                t.fail(node, "scope", [fid], code="incomplete_branch")
        else:
            table = f"site[{site.idx}].route[{len(site.routes)}]"
            route = deepcopy(attrs) | combined
            terminal(site, node, args, route, table)
            if node.start in t.entries and condition:
                t.entries[node.start]["feature_ids"].extend(match_ids(condition))
                t.link(node, table)
            link_sources(t, branch_sources, table)
            if len(site.routes) >= 256:
                t.fail(node, "limit", code="limit_routes")
                return False
            site.routes.append(route)
            t.order[t.site].append(label(display(combined)))
        if not condition:
            total = True
            terminal_op = op
    return total
