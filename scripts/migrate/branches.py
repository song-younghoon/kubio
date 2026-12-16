"""Session sites have one exclusive branch group and at most one URI edit.

Use the ordinary matchers and path order, but prove a terminal action for each
branch independently. Route sorting never crosses the authentication step.
"""

import re
from collections import Counter
from dataclasses import dataclass, field

from .actions import words
from .parser import Node
from .report import BLOCK, label
from .routes import display, link_sources, match_ids, ordered, split
from .session import FIELDS, protected, public


@dataclass
class Branch:
    node: Node = field(repr=False)
    condition: dict = field(repr=False)
    named: Node | None
    rank: int
    order: str
    action: dict = field(default_factory=dict, repr=False)
    shadowed_by: int | None = None

    @property
    def auth(self):
        if "forward_auth" in self.action:
            return "session"
        if "basic_auth" in self.action:
            return "basic"
        return "public"

    @property
    def proxy_node(self):
        # Protected chains always end in a proxy. Do not search for a directive
        # by name in arbitrary child rows such as Basic account definitions.
        if self.auth == "public":
            return self.node.children[0]
        chain = self.node if words(self.node)[0] == "route" else self.node.children[0]
        return chain.children[-1]

    def targets(self, pools):
        if name := self.action.get("upstream"):
            return pools[name][0]["targets"]
        return [self.action["proxy"]] if "proxy" in self.action else []

    def covers(self, other):
        """True when every request to the other branch is claimed here."""
        match = self.condition
        path = display(match).lower()
        dest = display(other.condition).lower()
        if (
            path != "*"
            and path != dest
            and not (path.endswith("/*") and dest.startswith(path[:-1]))
        ):
            return False
        if "method" in match and match["method"] != other.condition.get("method"):
            return False
        if "query" in match and match["query"] != other.condition.get("query"):
            return False

        def headers(c):
            return {k.lower(): v for k, v in c.get("headers", {}).items()}

        return "headers" not in match or headers(match) == headers(other.condition)

    def describe(self, pools):
        """Report predicate kinds and destinations, never header or query values."""
        a = self.action
        has_edit = "rewrite" in a or "strip_prefix" in a
        change = "none"
        if has_edit:
            change = "before_auth" if a.get("rewrite_before_auth") else "after_auth"
        query = "preserve"
        if "rewrite_query" in a:
            query = "replace" if a["rewrite_query"] else "clear"
        summary = {
            "rank": self.rank,
            "order": self.order,
            "group": 1,
            "shadowed_by": self.shadowed_by,
            "matcher_line": self.named.location()["line"] if self.named else None,
            "method": self.condition.get("method"),
            "header": bool(self.condition.get("headers")),
            "query": bool(self.condition.get("query")),
            "auth": self.auth,
            "verify": label("/" + a["forward_auth"]["url"].split("/", 3)[3])
            if self.auth == "session"
            else None,
            "transform": change,
            "path": label(a["rewrite"])
            if "rewrite" in a
            else "strip_prefix"
            if a.get("strip_prefix")
            else "original",
            "query_action": query,
            "origin": a.get("proxy"),
            "status": a.get("respond", {}).get("status"),
        }
        if name := a.get("upstream"):
            p, defaults = pools[name]
            summary["pool"] = {
                "name": name,
                "line": self.proxy_node.tokens[0].line,
                "targets": p["targets"],
                "balance": p["balance"],
                "balance_source": "caddy_default"
                if "balance" in defaults
                else "explicit",
                "random_ties": p.get("random_ties", False),
                "health_path": label(p["health_path"]) if "health_path" in p else None,
                "health_counting": p.get("health_counting", "consecutive")
                if "health_path" in p
                else None,
                "passive_health": p["passive_health"],
                "retries": p["retries"],
            }
            if "fail_duration_ms" in p:
                summary["pool"]["window"] = {
                    "fail_duration_ms": p["fail_duration_ms"],
                    "max_fails": p["max_fails"],
                    "max_fails_source": "caddy_default"
                    if "max_fails" in defaults
                    else "explicit",
                    "unhealthy_status": p.get("unhealthy_status", []),
                    "unhealthy_latency_ms": p.get("unhealthy_latency_ms"),
                }
        return summary


def valid_match(t, node, condition, named):
    # A named matcher must have exactly one path. Keep the same comparator
    # domain for all handles rather than length-sorting pathless predicates.
    if named is None:
        return True
    if "path" not in condition and "path_prefix" not in condition:
        t.fail(node, "match", ["M09"])
        return False
    for k in condition.get("headers", {}):
        if (
            not re.fullmatch(r"x-[a-z0-9][a-z0-9-]{0,60}", k.lower())
            or k.lower().startswith(("x-forwarded-", "x-authenticated-"))
            or k.lower() in FIELDS
        ):
            t.fail(node, "match", ["M07"], code="session_match_header")
            return False
    return True


def branches(site, nodes):
    t = site.trace
    explicit = len(nodes) == 1 and words(nodes[0]) == ["route"]
    if explicit:
        outer = nodes[0]
        nodes = outer.children or []
        if nodes and words(nodes[0])[0] not in ("handle", "handle_path"):
            return [Branch(outer, {}, None, 1, "route")]
        t.note(outer, ["R02"], targets=[site.table + ".route"])
    if len(nodes) > 256:
        t.fail(nodes[256], "limit", ["R03"], code="limit_routes")
        return []
    rows = []
    fallback = None
    for node in nodes:
        op, *args = words(node)
        if (
            op not in ("handle", "handle_path")
            or len(args) > 1
            or not node.children
            or args == ["*"]
        ):
            t.fail(node, "session_scope", ["R03", "A03"])
            continue
        if not (row := split(site, node)):
            if args and args[0].startswith("/"):
                t.fail(site.node, "session_scope", ["R03", "A03"])
            continue
        _, match, extra, named = row
        if extra or not valid_match(t, node, match, named):
            t.fail(node, "session_scope", ["R03", "A03"])
            continue
        if op == "handle_path" and ("path_prefix" not in match or named):
            t.fail(node, "session_scope", ["R04", "A03"])
            continue
        if not match:
            if fallback:
                t.fail(node, "scope", ["R03", "M22"], code="duplicate_fallback")
                continue
            fallback = node
        elif fallback and explicit:
            t.fail(node, "scope", ["R02", "M22"], code="unreachable_conflict")
            continue
        rows.append(row)
    if not fallback:
        t.fail(site.node, "scope", ["R03", "M22"], code="missing_fallback")
    return [
        Branch(node, match, named, i, "route" if explicit else "default")
        for i, (node, match, _, named) in enumerate(
            rows if explicit else ordered(rows), 1
        )
    ]


def lower(site, branch):
    t = site.trace
    node, match = branch.node, branch.condition
    op = words(node)[0]
    strip = op == "handle_path"
    table = f"{site.table}.route[{branch.rank - 1}]"
    t.scope(node, display(match))
    if op == "route":
        action = protected(site, node, table, match, False)
    else:
        ids = [
            "R02" if branch.order == "route" else "R01",
            "R04" if strip else "R03",
            *match_ids(match),
        ]
        if branch.named:
            ids.append("M09")
            link_sources(t, [branch.named], table)
        targets = [table]
        if strip:
            targets.extend([table + ".strip_prefix", table + ".rewrite_before_auth"])
        t.note(node, ids, targets=targets)
        if len(node.children) != 1:
            t.fail(node, "session_scope", ["A03", "R05"], code="incomplete_branch")
            return
        child = node.children[0]
        if words(child)[0] == "route":
            action = protected(site, child, table, match, strip)
        elif strip:
            t.fail(node, "session_scope", ["R04", "A03"])
            return
        else:
            action = public(site, node, table)
    if action:
        if "query" in match:
            t.link(node, table + ".strict_query")
            action["strict_query"] = True
        branch.action = action


def check_group(site, group):
    t = site.trace
    pools = site.compiler.pools
    origins = [[v.lower() for v in b.targets(pools)] for b in group]
    uses = Counter(x for targets in origins for x in targets)
    sessions = {
        x
        for b, targets in zip(group, origins, strict=True)
        if b.auth == "session"
        for x in targets
    }
    checks = {
        b.action["forward_auth"]["url"].split("/", 3)[2]
        for b in group
        if b.auth == "session"
    }
    total = 0
    for index, b in enumerate(group):
        if not b.action:
            continue
        name = b.action.get("upstream")
        least = name and pools[name][0]["balance"] == "least_conn"
        for slot, target in enumerate(origins[index], 1):
            proxy = b.proxy_node
            token = proxy.tokens[slot]
            authority = target.split("/", 3)[2]
            port = authority.split(":")[1]
            total += 1
            if total > 1024:
                t.fail(proxy, "limit", ["P01"], code="limit_targets", at=token)
            elif authority in checks or (
                authority.startswith("localhost:")
                and any(c.endswith(":" + port) for c in checks)
            ):
                t.fail(proxy, "session_proxy", ["A03", "P01"], at=token)
            elif b.auth == "basic" and target in sessions:
                t.fail(proxy, "session_basic", ["A02", "A03"], at=token)
            elif b.auth == "public" and target not in sessions:
                t.fail(proxy, "session_public", ["A03", "H02"], at=token)
            elif name and "fail_duration_ms" in pools[name][0] and uses[target] > 1:
                t.fail(proxy, "shared_passive", ["P17"], at=token)
            elif least and uses[target] > 1:
                t.fail(proxy, "shared_least_conn", ["P07"], at=token)
        for first in group[:index]:
            if not first.action or not first.covers(b):
                continue
            if b.covers(first):
                t.fail(b.node, "scope", ["R03"], code="duplicate_branch")
                break
            b.shadowed_by = b.shadowed_by or first.rank
            if first.auth != b.auth:
                t.fail(b.node, "session_shadow", ["R03", "A03"])
                break

        row = t.entries[b.node.start]
        row["branch"] = b.describe(pools)
        if b.shadowed_by and row["decision"] not in BLOCK:
            row.update(
                decision="shadowed",
                code="covered_branch",
                reason=f"앞선 {b.shadowed_by}번 분기에서 처리가 끝나 이 경로의 원점은 선택되지 않습니다.",
            )
        site.routes.append(b.condition | b.action)
        t.order[t.site].append(label(display(b.condition)))


def compile_session(site, nodes):
    t = site.trace
    if (
        not site.tls
        or site.compiler.site_count != 1
        or len(nodes) + 2 + len(site.named) != len(site.node.children)
        or {"host", "tls"} != site.fields.keys()
    ):
        t.fail(site.node, "session_scope", ["A03", "L01"])
        return
    group = branches(site, nodes)
    for branch in group:
        lower(site, branch)
    check_group(site, group)
    if not any(b.auth == "session" for b in group) and not any(
        row["site"] == t.site and row["decision"] in BLOCK for row in t.entries.values()
    ):
        t.fail(site.node, "session_scope", ["R03", "A03"])
    t.entries[site.node.start]["expansion"] = {
        "matchers": len(site.named),
        "branches": len(group),
        "routes": len(site.routes),
        "accounts": len(site.auth_node.children) if site.auth_node else 0,
        "expanded_accounts": site.compiler.expanded_users,
    }
