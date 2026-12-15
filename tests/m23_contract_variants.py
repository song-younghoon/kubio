"""Controlled changes to the HTTP input. These never contribute to the 46-case score."""

from copy import deepcopy

import m22_sites_cases as cases

REFERENCE = "sites-minus-health-timeout"
TIMEOUT = "\t\t\thealth_timeout 500ms\n"
VARIANTS = {
    "host": ("spa.api", "spa.test", "portal-alt.test"),
    "port": ("rules.match", "", ""),
    "origin": (
        "spa.keep",
        "handle /keep/* {\n\t\treverse_proxy 127.0.0.1:@A@",
        "handle /keep/* {\n\t\treverse_proxy 127.0.0.1:@B@",
    ),
    "prefix": ("spa.strip", "handle_path /api/*", "handle_path /rpc/*"),
    "matcher": ("rules.match", "@write", "@publish"),
    "header": ("rules.match", "header X-Mode blue", "header X-Mode green"),
    "root": ("spa.get", "./public", "./content-v23"),
    "whitespace": (
        "spa.slash",
        "\tbind 127.0.0.1",
        "\n    # bind to the loopback only\n    bind   127.0.0.1   # listener\n",
    ),
    "explicit-order": (
        "rules.route",
        'respond "explicit" 200\n\t\t\tredir * /unreachable 308',
        'redir * /unreachable 308\n\t\t\trespond "explicit" 200',
    ),
    "normal-order": (
        "rules.sort",
        'respond "unreachable" 200\n\t\tredir * /sorted 308',
        'redir * /sorted 308\n\t\trespond "unreachable" 200',
    ),
    "method": ("rules.match", "method POST", "method GET"),
    "rewrite": ("rules.rewrite", "/target?foo=bar", "/item?source=v23"),
    "redirect": ("rules.redirect", "/new?{query}", "/moved?{query}"),
    "path": ("spa.keep", "handle /keep/*", "handle /retain/*"),
}


def fixture(name, port, origins):
    source = (cases.HERE / "Caddyfile.in").read_text()
    if source.count(TIMEOUT) != 1:
        raise ValueError("review changed M22 probe fixture")
    if name != "original":
        source = source.replace(TIMEOUT, "")
    root = "public"
    expected = cases.CASES
    if name in VARIANTS:
        case, old, new = VARIANTS[name]
        if old and old not in source:
            raise ValueError("variation no longer matches")
        source = source.replace(old, new)
        spec = deepcopy(cases.CASES[case])
        request = spec["request"]
        if name == "host":
            request["headers"]["Host"] = new
        elif name == "port":
            request["headers"]["Host"] = f"rules.test:{port}"
        elif name == "origin":
            spec["origins"] = ["B"]
        elif name == "prefix":
            request["target"] = request["target"].replace("/api/", "/rpc/")
        elif name == "header":
            request["headers"]["X-Mode"] = "green"
        elif name == "root":
            root = "content-v23"
        elif name == "explicit-order":
            spec = cases.rules("/explicit", status=308, location="/unreachable")
        elif name == "method":
            spec = cases.submit(method="GET", body=cases.PROXY, origins=["B"])
        elif name == "rewrite":
            spec["upstream"] = new
        elif name == "redirect":
            spec["location"] = spec["location"].replace("/new?", "/moved?")
        elif name == "path":
            request["target"] = request["target"].replace("/keep/", "/retain/")
        expected = {case: spec}
    elif name not in ("original", REFERENCE):
        raise ValueError("unknown variant")
    for key, value in {"PORT": port, **origins}.items():
        source = source.replace(f"@{key}@", str(value))
    return source, root, expected
