"""M35 reproducible synthetic profile. Every 20 requests form a smaller complete mix."""


def pattern():
    group = [
        "post",
        "static",
        "get",
        "public",
        "static",
        "get",
        "public",
        "deny",
        "static",
        "public",
        "static",
        "get",
        "public",
        "static",
        "get",
        "static",
        "static",
        "get",
        "public",
        "static",
    ]
    return group * 4 + group[1:] + group[:1]
