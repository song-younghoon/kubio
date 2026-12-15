"""Site requirements fixed before starting any reference or candidate server."""

from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "examples/m22/sites"
ASSETS = {
    name: (HERE / "public" / path).read_text()
    for name, path in {
        "shell": "index.html",
        "main": "assets/main.txt",
        "help": "assets/doc/index.html",
    }.items()
}


def case(
    path,
    body="",
    status=200,
    *,
    host="spa.test",
    method="GET",
    payload="",
    headers=None,
    count=1,
    **checks,
):
    return {
        "request": {
            "method": method,
            "target": path,
            "body": payload,
            "headers": {"Host": host, "Accept-Encoding": "identity", **(headers or {})},
        },
        "body": body,
        "status": status,
        "count": count,
        **checks,
    }


def rules(path, *args, **kwargs):
    return case(path, *args, host="rules.test:8088", **kwargs)


def submit(
    *, method="POST", mode="blue", lane="fast", host="rules.test:8088", **kwargs
):
    return case(
        f"/submit?lane={lane}&k=a%2Bb",
        method=method,
        payload="synthetic write" if method == "POST" else "",
        host=host,
        headers={"X-Mode": mode, "X-Discard": "original"},
        **kwargs,
    )


def request_for(spec, validators):
    req = spec["request"]
    headers = {
        k: validators[v[1:]] if v.startswith("$") else v
        for k, v in req["headers"].items()
    }
    return {**req, "headers": headers}


MAIN = "/assets/main.txt"
TEXT = ASSETS["main"]
PROXY = "from origin"
MISS = {"body": "unmatched", "status": 404}
CASES = {
    "spa.root": case("/", ASSETS["shell"]),
    "spa.deep": case("/user/42?page=home", ASSETS["shell"]),
    "spa.apix": case("/apix", ASSETS["shell"]),
    "spa.api": case("/api", PROXY, origins=["A"]),
    "spa.slash": case("/api/", PROXY, origins=["A"], upstream="/"),
    "spa.strip": case(
        "/api/v1?name=a%20b&v=1&v=2",
        PROXY,
        origins=["A"],
        upstream="/v1?name=a%20b&v=1&v=2",
    ),
    "spa.case": case("/API/V1", PROXY, origins=["A"], upstream="/V1"),
    "spa.api404": case(
        "/api/missing", "api missing", 404, origins=["A"], upstream="/missing"
    ),
    "spa.keep": case("/keep/v1?k=9", PROXY, origins=["A"]),
    "spa.asset404": case("/assets/missing.js", "missing asset", 404),
    "spa.get": case(MAIN, TEXT, length=len(TEXT), vary=True),
    "spa.head": case(MAIN, method="HEAD", length=len(TEXT), vary=True),
    "spa.range": case(MAIN, TEXT[2:7], 206, length=5, headers={"Range": "bytes=2-6"}),
    "spa.etag": case(MAIN, status=304, headers={"If-None-Match": "$etag"}),
    "spa.modified": case(
        MAIN, status=304, headers={"If-Modified-Since": "$last-modified"}
    ),
    "spa.dir": case(
        "/assets/doc?k=9", status=308, location="/assets/doc/?k=9", canonical=True
    ),
    "spa.file": case(
        MAIN + "/?k=9", status=308, location=MAIN + "?k=9", canonical=True
    ),
    "spa.index": case("/assets/doc/", ASSETS["help"]),
    "spa.gzip": case(
        MAIN, TEXT, headers={"Accept-Encoding": "gzip"}, coding="gzip", vary=True
    ),
    "spa.zstd": case(
        MAIN,
        TEXT,
        headers={"Accept-Encoding": "zstd, gzip;q=0.5"},
        coding="zstd",
        vary=True,
    ),
    "rules.host": submit(host="other.test:8088", body=PROXY, origins=["A"]),
    "rules.match": submit(body=PROXY, origins=["B"]),
    "rules.method": submit(method="GET", **MISS),
    "rules.header": submit(mode="green", **MISS),
    "rules.query": submit(lane="slow", **MISS),
    "rules.redirect": rules(
        "/old?a=x%2By&a=2", status=307, location="/new?a=x%2By&a=2"
    ),
    "rules.rewrite": rules(
        "/rewrite?discard=1", PROXY, origins=["A"], upstream="/target?foo=bar"
    ),
    "rules.cookies": rules("/cookies", "cookies"),
    "rules.forward": rules(
        "/forward",
        PROXY,
        origins=["A"],
        headers={
            "X-Forwarded-For": "192.0.2.50",
            "X-Forwarded-Host": "wrong.test",
            "X-Forwarded-Proto": "https",
        },
    ),
    "rules.sort": rules("/priority", status=308, location="/sorted"),
    "rules.route": rules("/explicit", "explicit"),
    "pool.healthy": rules("/pool", PROXY, count=4, origins=["A", "B"]),
    "pool.exclude": rules("/pool", PROXY, count=4, origins=["B"]),
    "pool.recover": rules("/pool", PROXY, count=4, origins=["A", "B"]),
}
