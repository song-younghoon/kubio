"""Compile supported site policies without invoking Caddy or reading other files."""

import re
from pathlib import Path

from .actions import (
    address,
    domain,
    local_path,
    milliseconds,
    reject,
    respond,
    serialize,
    valid_port,
    words,
)
from .auth import IDENTITY, boundaries
from .branches import compile_session
from .counting import CHOICE, selection
from .parser import ParseError, parse, walk
from .report import Trace, diagnostic, new_report
from .routes import dispatch, matcher
from .session import contains_session


def resource(node, base, values, trace):
    try:
        return tuple(local_path(base, v) for v in values)
    except ValueError:
        trace.fail(node, "mapping")
        return ()


class Site:
    def __init__(self, compiler, node, idx):
        self.compiler = compiler
        self.trace = compiler.trace
        self.node = node
        self.idx = idx
        self.named = {}
        self.root_node = None
        self.root = None
        self.error = None
        self.error_node = None
        self.routes = []
        self.fields = {}
        self.tls = False
        self.auth_node = None
        self.table = f"site[{idx}]"

    def prepare(self, node):
        t = self.trace
        cfg = self.compiler
        op, *args = words(node)
        if op == "bind":
            if (
                node.children is not None
                or len(args) != 1
                or not address(args[0] + ":1")
            ):
                t.fail(node, "listener", ["S04"])
                return
            addr = args[0] + ":" + self.port
            key = "https_listen" if self.tls else "http_listen"
            if cfg.server.setdefault(key, addr) != addr:
                t.fail(node, "listener", ["S04"], code="listener_conflict")
            else:
                t.note(node, ["S04"], targets=["server." + key])
        elif op == "tls":
            if not self.tls or len(args) != 2 or node.children is not None:
                t.fail(node, "tls", ["L03" if args[:1] == ["internal"] else "L01"])
                for child in node.children or []:
                    reject(t, child)
                return
            paths = resource(node, cfg.base, args, t)
            if not paths:
                return
            cfg.identities.add(paths)
            pair = ("cert", "key")
            if ("cert" in cfg.maps) != ("key" in cfg.maps) or (
                "cert" in cfg.maps and len(cfg.identities) != 1
            ):
                t.fail(node, "mapping", ["L01"])
                return
            self.fields["tls"] = {
                k: cfg.maps.get(k, v) for k, v in zip(pair, paths, strict=True)
            }
            t.note(
                node,
                ["L01"],
                targets=[self.table + ".tls"],
                decision="mapped" if "cert" in cfg.maps else "automatic",
            )
        elif op == "root":
            if args[:1] == ["*"]:
                args = args[1:]
            if len(args) != 1 or node.children is not None:
                t.fail(node, "mapping", ["F01"])
                return
            paths = resource(node, cfg.base, args, t)
            if paths:
                cfg.roots.add(paths[0])
                self.root_node = node
                self.root = cfg.maps.get("root", paths[0])
                t.note(
                    node,
                    ["F01"],
                    decision="mapped" if "root" in cfg.maps else "automatic",
                )
        elif op == "encode":
            if node.children is not None or args != ["zstd", "gzip"]:
                t.fail(node, "unknown", ["E05"])
            else:
                self.fields["compress"] = True
                t.note(node, ["E01", "E02"], targets=[self.table + ".compress"])
        elif op == "handle_errors":
            if args == ["404"] and len(node.children or []) == 1:
                child = node.children[0]
                action = respond(words(child)[1:])
                if (
                    words(child)[0] == "respond"
                    and child.children is None
                    and action
                    and action["respond"]["status"] == 404
                ):
                    self.error = action["respond"]["body"]
                    self.error_node = node
                    t.note(node, ["H09"])
                    t.note(child, ["H09", "H06"])
                    return
            t.fail(node, "scope", ["H16"])

    def compile(self):
        t = self.trace
        n = self.node
        cfg = self.compiler
        t.site = f"site[{self.idx}]"
        t.scope(n, "*")
        raw = words(n)
        spec = (
            re.fullmatch(r"(http|https)://([A-Za-z0-9.-]+):([0-9]+)", raw[0])
            if len(raw) == 1
            else None
        )
        if not spec or not domain(spec[2]) or not valid_port(spec[3]) or not n.children:
            t.fail(n, "listener", ["S01"], code="explicit_site")
            return
        scheme, host, self.port = spec.groups()
        if (scheme, self.port) in (("http", "443"), ("https", "80")):
            t.fail(n, "listener", ["S01"], code="scheme_port", decision="invalid")
            return
        self.tls = scheme == "https"
        host = host.lower()
        t.site = host
        t.scope(n, "*")
        if host in t.order or (cfg.scheme and cfg.scheme != scheme):
            t.fail(n, "listener", ["S01"], code="duplicate_or_mixed_site")
            return
        t.order[host] = []
        cfg.scheme = scheme
        self.fields["host"] = host
        if not self.tls:
            self.fields["tls"] = "off"
        t.note(n, ["S01"], targets=[self.table + ".host", self.table + ".tls"])
        seen = set()
        rest = []
        for child in n.children:
            op = words(child)[0]
            if op.startswith("@"):
                matcher(self, child)
            elif op in ("root", "tls", "bind", "encode", "handle_errors"):
                if op in seen:
                    t.fail(child, "scope", code="duplicate_policy", decision="invalid")
                else:
                    self.prepare(child)
                seen.add(op)
            else:
                rest.append(child)
        if "bind" not in seen:
            t.fail(n, "listener", ["S04"], code="bind_required")
        if self.tls and ("tls" not in seen or not cfg.protocols or not cfg.manual):
            t.fail(n, "tls", ["L01", "L13", "L17"], code="manual_tls_required")
        if (
            self.root is None
            and "root" in cfg.maps
            and any(words(d)[0] == "file_server" for d in walk(rest))
        ):
            self.root = cfg.maps["root"]
            cfg.roots.add(None)
        if contains_session(rest):
            compile_session(self, rest)
        else:
            if not dispatch(self, rest):
                t.fail(n, "scope", code="missing_fallback")
            boundaries(self, rest)
        for _, definition in self.named.values():
            if not t.entries[definition.start]["targets"]:
                t.fail(definition, "match", ["M09"], code="unused_matcher")
        if not any("files" in route for route in self.routes):
            for unused in (self.root_node, self.error_node):
                if unused:
                    t.fail(unused, "scope", code="unused_files_policy")
        cfg.sites.append((self.fields, self.routes))


class Compiler:
    def __init__(self, path, maps, nodes, probe_counting, auth_input):
        self.auth_input = auth_input
        self.probe_counting = probe_counting
        self.trace = Trace(path, nodes)
        self.base = path.parent
        self.maps = maps
        self.server = {}
        self.sites = []
        self.pools = {}
        self.grace = None
        self.manual = False
        self.protocols = False
        self.scheme = None
        self.expanded_users = 0
        self.public_proxies = []
        self.roots = set()
        self.identities = set()

    def options(self, node):
        t = self.trace
        t.note(
            node,
            decision="environment",
            reason="전역 설정을 모든 사이트에 적용합니다.",
            targets=["server"],
        )
        seen = set()
        for n in node.children:
            key, *a = words(n)
            if key in seen:
                t.fail(n, "scope", decision="invalid", code="duplicate_global")
                continue
            seen.add(key)
            if key == "servers":
                if not a and len(n.children or []) == 1:
                    line = n.children[0]
                    if line.children is None and words(line) == [
                        "protocols",
                        "h1",
                        "h2",
                    ]:
                        self.protocols = True
                        self.server["http3"] = False
                        for part in (n, line):
                            t.note(part, ["L13"], targets=["server.http3"])
                        continue
                t.fail(n, "tls", ["L13"], code="protocols")
                for sub in n.children or []:
                    if words(sub)[0] == "protocols":
                        t.fail(sub, "tls", ["L14"] if "h3" in words(sub) else ["L13"])
                    else:
                        reject(t, sub)
            elif n.children is not None:
                reject(t, n)
            elif key == "auto_https" and a == ["off"]:
                self.manual = True
                t.note(n, ["L17"], targets=["site[*].tls"], decision="environment")
            elif (key in ("admin", "persist_config") and a == ["off"]) or (
                key == "admin" and len(a) == 1 and address(a[0], True)
            ):
                t.note(
                    n,
                    ["O11"],
                    decision="environment",
                    verify="로컬 관리 소켓 권한과 TOML 복구본을 확인하세요.",
                )
            elif (
                key == "grace_period"
                and len(a) == 1
                and (ms := milliseconds(a[0]))
                and ms % 1000 == 0
            ):
                self.grace = ms
                self.server["limits"] = {"grace_s": ms // 1000}
                t.note(
                    n,
                    ["O13"],
                    targets=["server.limits.grace_s"],
                    decision="environment",
                )
            elif key in ("admin", "persist_config", "auto_https", "grace_period"):
                fid = {
                    "admin": "O11",
                    "persist_config": "O11",
                    "auto_https": "L17",
                    "grace_period": "O13",
                }[key]
                t.fail(
                    n,
                    "tls" if key == "auto_https" else "scope",
                    [fid],
                    code="global_option",
                )
            else:
                reject(t, n)

        t.entries[node.start]["feature_ids"] = sorted(
            {
                fid
                for child in node.children
                for fid in t.entries[child.start]["feature_ids"]
            }
        )

    def convert(self, nodes):
        t = self.trace
        anchor = nodes[0]
        if not anchor.tokens:
            self.options(anchor)
            nodes = nodes[1:]
        self.site_count = len(nodes)
        if not nodes or len(nodes) > 128:
            t.fail(anchor, "syntax", code="site_count", decision="invalid")
        else:
            for index, node in enumerate(nodes):
                key = words(node)[0]
                if key == "import" or key.startswith("("):
                    t.fail(node, "expansion", ["S06"])
                else:
                    Site(self, node, index).compile()
        # Another site may point to the same upstream through an alias. A
        # public proxy must scrub untrusted identity and credential fields.
        if self.expanded_users:
            for proxy in self.public_proxies:
                t.fail(
                    proxy,
                    "auth_boundary",
                    ["A02", "H02"],
                    code="untrusted_public_origin",
                )
        if self.scheme == "https":
            first = nodes[0]
            addr = self.maps.get("http_listen")
            if not addr:
                t.fail(first, "http_listener", ["L17"], decision="mapping_required")
            elif not address(addr, True) or self.server.get("https_listen") in (
                addr,
                "0.0.0.0:" + addr.split(":")[1],
            ):
                t.fail(first, "listener", ["L17"], code="loopback_only")
            else:
                self.server["http_listen"] = addr
                row = t.entries[first.start]
                if row["decision"] == "automatic":
                    row.update(
                        decision="mapped",
                        code="http_listener",
                        reason="명시한 루프백 HTTP 리스너에서만 HTTPS로 이동합니다. 평문 서비스는 제공하지 않습니다.",
                    )
                    row["feature_ids"].append("L17")
                    t.link(first, "server.http_listen")
        elif "http_listen" in self.maps:
            t.fail(anchor, "mapping")
        if ("root" in self.maps and len(self.roots) != 1) or (
            {"cert", "key"} & self.maps.keys() and len(self.identities) != 1
        ):
            t.fail(anchor, "mapping")
        for node in t.nodes:
            if node.tokens and words(node)[0] == "import":
                t.fail(node, "expansion", ["S06"])
            # A placeholder is interpreted only in its whitelisted position.
            args = words(node)
            for i, tok in enumerate(node.tokens):
                if not any(c in tok.value for c in "{}"):
                    continue
                if (
                    (
                        args[0] == "header_up"
                        and i == 2
                        and tok.value == "{upstream_hostport}"
                    )
                    or (
                        i == 2
                        and tok.value == IDENTITY
                        and t.entries.get(node.start, {}).get("code") == "auth_identity"
                    )
                    or (args[0] == "try_files" and i == 1 and tok.value == "{path}")
                    or (
                        args[0] == "redir"
                        and tok.value.endswith("?{query}")
                        and "{" not in tok.value[:-7]
                    )
                ):
                    continue
                if t.entries.get(node.start, {}).get("decision") == "invalid":
                    t.entries.pop(node.start)
                t.fail(
                    node, "expansion", ["S10"], code="unsupported_placeholder", at=tok
                )

        report = t.finish()
        if report["status"] != "ready":
            return report, None
        return report, serialize(self.server, self.pools, self.sites)


def analyze(source, path, mappings, *, probe_counting=None, auth_input=None):
    if auth_input not in (None, "session"):
        raise ValueError("unknown authentication input profile")
    if probe_counting not in (None, CHOICE):
        raise ValueError("unknown probe counting policy")
    report, text = _compile(source, path, mappings, probe_counting, auth_input)
    selection(report, mappings, probe_counting, auth_input)
    return report, text


def _compile(source, path, mappings, probe_counting, auth_input):
    """No expansion, implicit paths, Caddy subprocesses or environment reads."""
    path = Path(path)
    try:
        nodes = parse(source)
    except ParseError as error:
        report = new_report(path)
        state = "unsupported" if error.code.startswith("unsupported") else "invalid"
        report["status"] = state
        report["items"].append(diagnostic(error.code, error.location, decision=state))
        return report, None
    # Bound expansion of inherited edits and the report's table references.
    all_nodes = list(walk(nodes))
    if (
        len(all_nodes) > 1024
        or sum(len(n.tokens) for n in all_nodes) > 4096
        or any(len(tok.value) > 4096 for n in all_nodes for tok in n.tokens)
    ):
        report = new_report(path)
        report["status"] = "unsupported"
        report["items"].append(
            diagnostic(
                "limit_conversion",
                nodes[0].location(),
                decision="unsupported",
                problem="limit",
            )
        )
        return report, None
    report, text = Compiler(path, mappings, nodes, probe_counting, auth_input).convert(
        nodes
    )
    # Substitution happens before tokenization in Caddy, even in comments.
    start = source.find("{$")
    if start >= 0:
        line = source.count("\n", 0, start) + 1
        col = start - source.rfind("\n", 0, start)
        loc = {
            "line": line,
            "column": col,
            "end_line": line,
            "end_column": col + 2,
            "start": start,
            "end": start + 2,
        }
        report["items"].insert(
            0,
            diagnostic(
                "environment",
                loc,
                ids=["S10"],
                decision="unsupported",
                problem="expansion",
            ),
        )
        report["status"] = "unsupported"
        for site in report["sites"]:
            site["status"] = "unsupported"
        text = None
    return report, text
