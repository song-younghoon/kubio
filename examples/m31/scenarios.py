"""Contracts sealed before any service starts. Each label scores one distinct claim."""

from pathlib import Path

SOURCE = Path(__file__).with_name("Caddyfile.in")
JITTER_MS = 110
MARGIN_MS = 45
DELAY_MS = 205
LATENCY_MS = 110


def order(target="A", code=200, *, at=None, delay=None, down=None, deny=False):
    return {
        "target": target,
        "code": code,
        "at_ms": at,
        "delay": delay,
        "probes_down": down,
        "deny": deny,
    }


def spec(
    groups,
    *,
    window=2000,
    limit=None,
    statuses="503",
    latency=False,
    active=None,
    balance="first",
):
    return {
        "fail_duration_ms": window,
        "max_fails": limit,
        "unhealthy_status": statuses.split(),
        "unhealthy_latency_ms": LATENCY_MS if latency else None,
        "interval_ms": active,
        "balance": balance,
        "groups": groups,
    }


# In serial tests only the selected business peer receives the specified response.
# The auth peer and readiness probes have their own schedules.
A, B = order(), order("B")
F = order(code=503)
NONE, DENY = order("-", 503), order("-", 403, deny=True)
MAIN = {
    "success-between-failures": [order(code=503, at=0), order(at=300)],
    "second-failure": [order(code=503, at=800)],
    "healthy-probes-while-blocked": [order("B", at=1200)],
    "first-expiry": [order(at=2400)],
    "last-expiry": [order(at=3200)],
}
CASES = {
    "off": spec(
        {
            "omitted": [
                F,
                order(at=300),
                order(code=503, at=800),
                order(at=1200),
                order(at=2400),
                order(at=3200),
            ]
        },
        window=None,
        statuses="",
        active=250,
    ),
    "orders": spec(MAIN, limit=2, active=250),
    "refail": spec(
        {
            "retained-failure-after-readmission": [
                F,
                order(at=300),
                order(code=503, at=800),
                order("B", at=1200),
                order(code=503, at=2400),
                order("B", at=2550),
            ]
        },
        limit=2,
        active=250,
    ),
    "all": spec(
        {
            "secondary-failure": [F, order("B", 503, at=320)],
            "local-503": [NONE],
            "denied-when-down": [DENY],
            "recover-first-only": [order(at=920)],
            "recover-both": [order(at=1350), F, B],
        },
        window=750,
    ),
    "exact": spec(
        {
            "unspecified-500": [order(code=500), A],
            "unspecified-429": [order(code=429), A],
            "implicit-threshold-one": [F, B],
        }
    ),
    "class": spec(
        {
            "class-excludes-499": [order(code=499), A],
            "class-lower": [order(code=500), A],
            "class-upper": [order(code=599), B],
        },
        limit=2,
        statuses="5xx",
    ),
    "disjoint": spec(
        {
            "disjoint-unlisted": [order(code=502), A],
            "disjoint-429": [order(code=429), A],
            "disjoint-503": [F, B],
        },
        limit=2,
        statuses="429 503",
    ),
    "three": spec({"three-spaced": [F, F, A, F, B]}, limit=3),
    "outside": spec(
        {"separated-failures": [F, order(code=503, at=500), A]}, window=300, limit=2
    ),
    "latency": spec(
        {
            "auth-wait": [order(delay="auth"), A],
            "slow-body": [order(delay="body"), A],
            "fast-503": [F, A],
            "slow-headers": [order(delay="header"), B],
        },
        statuses="",
        latency=True,
    ),
    "combined": spec(
        {
            "active-only": [order("B", down="A"), order(down="")],
            "both-constraints": [F, order("B", down="A")],
            "active-returns-first": [order("B", down="")],
            "passive-returns-last": [order(at=1300)],
            "passive-returns-first": [
                order(code=503, at=1400),
                order("B", down="A"),
                order("B", at=2450),
            ],
            "active-returns-last": [order(down="")],
        },
        window=780,
        active=80,
    ),
}
for name, statuses, lag, count in [
    ("repeat", "503 503", False, 2),
    ("overlap", "503 5xx", False, 2),
    ("latency-status", "503", True, 2),
    ("triple", "503 5xx", True, 3),
]:
    for k in (count, count + 1):
        label = f"{name}-threshold-{k}"
        CASES[label] = spec(
            {
                label: [
                    order(code=503, delay="header" if lag else None),
                    B if k == count else A,
                ]
            },
            limit=k,
            statuses=statuses,
            latency=lag,
        )
for name in ("round_robin", "random", "least_conn"):
    CASES[name] = spec(
        {name + "-survivor": [order("either", 503), order("other"), order("other")]},
        balance=name,
    )

# Continue the off control on its original TLS connection, installing orders
# and rolling back byte-for-byte. These Kubio-only steps are scored separately.
APPLY = {
    "apply": [F, F, B, order("B", 503), order("B", 503), NONE, DENY],
    "fully-expired": [order(at=2360)],
}
ROLLBACK = {"rollback": [F, F, A]}


def render(ports, policy):
    text = SOURCE.read_text()
    directives = ["lb_policy " + policy["balance"]]
    if period := policy["interval_ms"]:
        directives.extend(
            ["health_uri /ready", f"health_interval {period}ms", "health_timeout 100ms"]
        )
    if duration := policy["fail_duration_ms"]:
        token = f"{duration // 1000}s" if duration % 1000 == 0 else f"{duration}ms"
        directives.append("fail_duration " + token)
    if k := policy["max_fails"]:
        directives.append(f"max_fails {k}")
    if statuses := policy["unhealthy_status"]:
        directives.append("unhealthy_status " + " ".join(statuses))
    if latency := policy["unhealthy_latency_ms"]:
        directives.append(f"unhealthy_latency {latency}ms")
    start = text.index("                    lb_policy")
    end = text.index("\n                }", start)
    result = (
        text[:start]
        + "\n".join("                    " + v for v in directives)
        + text[end:]
    )
    if policy is CASES["orders"] or policy is CASES["refail"]:
        assert result == text
    return (
        result.replace("@TLS@", str(ports["TLS"]))
        .replace("@AUTH@", str(ports["AUTH"]))
        .replace("@TARGETS@", " ".join(f"127.0.0.1:{ports[target]}" for target in "AB"))
    )
