"""Independent reconstruction of M20 Go driver windows from the JSON wire format."""

from collections import Counter
from hashlib import sha256
from math import isclose, isfinite

PEER = ("ok", "errors", "reused", "http_503")
FAILURES = ("bad_status", "invalid_response", "transport_errors")
TOTALS = (
    PEER
    + FAILURES
    + (
        "started",
        "planned",
        "missed",
        "timeouts",
        "after_window_ok",
        "after_window_errors",
    )
)
COMPONENTS = ("launch_p99_ms", "service_p99_ms")


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _counts(record, keys):
    for key in keys:
        _require(type(record[key]) is int and record[key] >= 0, "invalid counter " + key)


def _finite(number):
    return type(number) in (float, int) and isfinite(number)


def _bucket(ns):
    # Upper bound of one of the driver's 128 subdivisions per power of two.
    return ns | ((1 << max(0, ns.bit_length() - 8)) - 1)


def _latencies(record, elapsed_ns):
    histogram = record["histogram"]
    _require(isinstance(histogram, dict), "missing histogram")
    buckets = []
    for key, n in histogram.items():
        ns = int(key)
        _require(
            str(ns) == key
            and 0 <= ns <= _bucket(elapsed_ns)
            and _bucket(ns) == ns
            and type(n) is int
            and n > 0,
            "invalid histogram bucket",
        )
        buckets.append((ns, n))
    _require(sum(n for _, n in buckets) == record["ok"], "histogram success count")
    buckets.sort()
    for p in (50, 95, 99):
        rank = (record["ok"] * p + 99) // 100
        value = 0
        for ns, n in buckets:
            rank -= n
            if rank <= 0:
                value = ns / 1e6
                break
        observed = record[f"p{p}_ms"]
        _require(_finite(observed) and observed == value, f"p{p} rank")
    # Only the end-to-end histogram is stored. Component percentiles are
    # bounded by it, but their sum is not the end-to-end percentile.
    for key in COMPONENTS:
        ms = record[key]
        _require(_finite(ms) and 0 <= ms <= record["p99_ms"], key + " range")
        ns = round(ms * 1e6)
        _require(_bucket(ns) == ns and ns / 1e6 == ms, key + " bucket")


def _ledger(record, planned, elapsed_ns, width):
    _counts(record, TOTALS)
    _require(
        record["started"] == record["ok"] + record["errors"]
        and record["planned"] == planned
        and record["missed"] == (planned - record["started"] if planned else 0),
        "scheduled, started, failed and missed counts",
    )
    _require(
        record["errors"] == sum(record[k] for k in FAILURES)
        and record["http_503"] <= record["bad_status"]
        and record["timeouts"] <= record["bad_status"] + record["transport_errors"],
        "failure categories",
    )
    _require(
        record["after_window_ok"] <= record["ok"]
        and record["after_window_errors"] <= record["errors"]
        and record["after_window_ok"] + record["after_window_errors"] <= width,
        "drain count",
    )
    elapsed = elapsed_ns / 1e9
    _require(
        _finite(record["seconds"])
        and abs(record["seconds"] - elapsed) < 1e-12
        and _finite(record["rps"])
        and isclose(record["rps"], record["ok"] / elapsed, rel_tol=1e-12),
        "elapsed or success RPS",
    )
    _latencies(record, elapsed_ns)


def _window(m, case, seconds, target):
    _require(
        case in ("H", "F", "S", "W", "M", "D", "T")
        and type(target) is int
        and 1024 <= target <= 65535
        and _finite(seconds)
        and 0 < seconds <= 8,
        "invalid window specification",
    )
    width = 128 if case == "W" else 32
    h2 = case in ("S", "M")
    count = {"M": 4, "S": 1}.get(case, width)
    lanes = count if h2 else 2
    alpn = "h2" if h2 else "http/1.1" if case == "T" else ""
    _require(
        m["protocol"] == ("HTTP/2.0" if h2 else "HTTP/1.1")
        and m["alpn"] == alpn
        and m["tls_version"] == ("TLS 1.3" if alpn else ""),
        "protocol, ALPN or TLS fallback",
    )
    _counts(m, ("body_bytes", "verified_bytes", "client_connections", "duration_ns", "drain_ns", "gomaxprocs"))
    warm = m["event"] == "ready"
    _require(
        (warm or m["event"] == "result")
        and m["gomaxprocs"] > 0
        and m["duration_ns"] == seconds * 1e9
        and m["drain_ns"] < 4_000_000_000,
        "event, GOMAXPROCS or window duration",
    )
    elapsed_ns = m["duration_ns"] + m["drain_ns"]
    tickets = 12000 * seconds if case == "F" else 0
    _require(tickets % lanes == 0, "uneven tickets")
    _ledger(m, int(tickets), elapsed_ns, width)
    _require(
        m["ok"] > 0 and (not warm or not m["errors"]) and (case == "W" or not m["http_503"]),
        "empty or invalid window",
    )
    size = 65536 if case == "D" else 1024
    digest = sha256(b"0123456789abcdef" * (size // 16)).hexdigest()
    _require(
        m["body_bytes"] == size and m["verified_bytes"] == size * m["ok"] and m["sha256"] == digest,
        "response body or byte accounting",
    )

    _require(
        isinstance(m["lanes"], list)
        and len(m["lanes"]) == lanes
        and isinstance(m["sockets"], list)
        and len(m["sockets"]) == m["client_connections"] == count,
        "connection or lane count",
    )
    peers = [[] for _ in range(lanes)]
    sockets = set()
    for s in m["sockets"]:
        _counts(s, PEER + ("lane", "port", "client_port", "concurrency", "peak", "dials"))
        _require(
            s["lane"] < lanes and s["port"] == target and 0 < s["client_port"] <= 65535 and s["dials"] == 1,
            "redial or invalid endpoint",
        )
        _require(
            s["peak"] == s["concurrency"] == width // count
            and s["ok"] + s["errors"] >= s["peak"]
            and s["http_503"] <= s["errors"]
            and s["reused"] == s["ok"] - int(warm),
            "stream distribution or socket reuse",
        )
        peers[s["lane"]].append(s)
        sockets.add((target, s["client_port"]))
    _require(len(sockets) == count, "duplicate socket")
    combined = Counter()
    for i, lane in enumerate(m["lanes"]):
        _ledger(lane, int(tickets) // lanes, elapsed_ns, width // lanes)
        _require(
            type(lane["port"]) is int and lane["port"] == target and len(peers[i]) == count // lanes,
            "socket assignment",
        )
        for key in PEER:
            _require(lane[key] == sum(s[key] for s in peers[i]), "peer " + key)
        combined.update(lane["histogram"])
    for key in TOTALS:
        _require(m[key] == sum(lane[key] for lane in m["lanes"]), "lane " + key)
    _require(dict(combined) == m["histogram"], "pooled histogram")
    for key in COMPONENTS:
        values = [lane[key] for lane in m["lanes"] if lane["ok"]]
        _require(min(values) <= m[key] <= max(values), "pooled " + key)
    return sockets


def check_window(m, case, seconds, target):
    """Validate one ready/result record and return its set of (target, client_port).

    Accounted errors remain visible to the scoring policy. The caller must
    compare socket sets across windows and check event order and CPU placement.
    """
    try:
        return _window(m, case, seconds, target)
    except (KeyError, TypeError, OverflowError) as exc:
        raise ValueError(f"invalid driver record: {exc}") from exc
