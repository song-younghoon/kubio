"""Product coverage. The legacy fixtures only exercise the original pair."""
PRODUCTS = ("kubio", "caddy", "nginx", "traefik")
LEGACY = PRODUCTS[:2]
CASES = ("a1", "rate", "h2", "tls-h1", "big")
DEFERRED = ("A3", "B1", "B2", "C")


def support(name, case):
    if name not in PRODUCTS or case not in CASES + DEFERRED:
        raise ValueError(f"unknown product or case {name}/{case}")
    if case == "C" and name == "traefik":
        return "미지원 (동일한 직접 파일·고정 응답 경로 없음)"
    return "환경상 미실행" if case in DEFERRED else "실행 가능"


def legacy(name):
    if name not in LEGACY:
        raise ValueError(f"no legacy adapter for {name}")
    return name


def guard(parser, flag="formal"):
    parser.add_argument("--profile", choices=("quick", "extended"), default="quick")
    args = parser.parse_args()
    if getattr(args, flag) and args.profile != "extended":
        parser.error(f"--{flag} requires separate L4 authorization and --profile extended")
    return args
