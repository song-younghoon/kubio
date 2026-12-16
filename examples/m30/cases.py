"""Frozen business expectations, independent of generated configuration."""

from lab import ORDER

N = 576
TOLERANCE = 0.09
MIRROR = "/mirror?view=full"
PUBLIC = "/public?view=full"
STAFF = "/staff?view=full"


def case(
    label, down, eligible, count=12, *, rule="cycle", path=ORDER, deny=(), watch=None
):
    return {
        "label": label,
        "down": down,
        "eligible": eligible,
        "samples": count,
        "rule": rule,
        "path": path,
        "deny": list(deny),
        "watch": watch,
    }


CASES = {
    "rr3": [
        case("healthy", "", "ABC"),
        case("deny-interleaved", "", "ABC", 9, deny=(2, 4, 6)),
        case("exclude-B", "B", "AC"),
        case("all-down", "ABC", "", 1),
        case("all-down-denied", "ABC", "", 1, deny=(1,)),
        case("B-only", "AC", "B", 3),
        case("return", "", "ABC"),
        case("exclude-A", "A", "BC"),
        case("exclude-C", "C", "AB"),
        case("restored", "", "ABC"),
    ],
    "rr2": [
        case("two-healthy", "", "AB", 8, deny=(2, 5)),
        case("only-A", "B", "A", 4),
        case("two-restored", "", "AB", 6),
    ],
    "implicit": [
        case("default", "", "ABC", N, rule="uniform"),
        case("default-exclude-B", "B", "AC", N, rule="uniform"),
    ],
    "random": [
        case("random", "", "ABC", N, rule="uniform"),
        case("random-exclude-B", "B", "AC", N, rule="uniform"),
    ],
    "bare": [case("two-default-no-probe", "", "AB", N, rule="uniform")],
    "first": [
        case("primary", "", "ABC", 6, rule="first"),
        case("standby", "A", "BC", 6, rule="first"),
        case("tertiary", "AB", "C", 6, rule="first"),
        case("failback", "", "ABC", 6, rule="first"),
    ],
    "least_conn": [
        case("equal", "", "AB", N, rule="uniform"),
        case("held-body", "", "AB", 9, rule="least"),
        case("after-release", "", "AB", N, rule="uniform"),
    ],
    "threshold": [
        case("start-down", "A", "B", 4, watch="A"),
        case("pass-one", "", "B", 4, watch="A"),
        case("interrupted", "A", "B", 4, watch="A"),
        case("pass-two", "", "AB", 4, watch="A"),
    ],
    "mixed": [
        case("session-primary", "B", "A", 4),
        case("independent", "B", "AB", 6, path=MIRROR),
        case("public", "B", "A", 2, path=PUBLIC),
        case("basic", "B", "CD", 4, path=STAFF),
        case("basic-denied", "B", "", 1, path=STAFF, deny=(1,)),
    ],
}
EXTRA = [
    case("switch-first", "", "AB", 4, rule="first"),
    case("rollback", "", "ABC", 6),
]
POOLS = {
    k: ("AB" if k in ("rr2", "bare", "least_conn", "threshold", "mixed") else "ABC")
    for k in CASES
}
