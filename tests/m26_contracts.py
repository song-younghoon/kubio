"""Pin the M26 CLI. Keep the M24 requests, oracles and input supplier intact."""

import re
from pathlib import Path
from unittest.mock import patch

import m24_contracts as contracts
from m24_contracts import (
    ROOT,
    SCHEMA,
    TARGETS,
    cases,
    previous,
    require,
    sha,
    sites,
    streams,
    tls,
    variants,
)


def plan(digests, executables, versions, varied):
    require(
        set(digests) == set(executables) == set(versions) == {"C", "X", "cli"}
        and all(re.fullmatch("[0-9a-f]{64}", s) for s in digests.values())
        and digests["C"] == streams.C_SHA
        and versions["C"] == "v2.11.9"
        and versions["cli"] == f"kubio-migrate M26 ({SCHEMA})"
        and re.fullmatch(r"kubio [0-9]+[.][0-9]+[.][0-9]+", versions["X"]),
        "reference version or binary",
    )
    sources = [
        Path(__file__),
        Path(contracts.__file__),
        *(Path(m.__file__) for m in (sites, cases, streams, previous, variants, tls)),
        sites.HERE / "Caddyfile.in",
        streams.SITE / "Caddyfile.in",
        *sorted((sites.HERE / "public").rglob("*")),
    ]
    return {
        "schema": "m26-contracts-1",
        "variants": varied,
        "tests": list(variants.VARIANTS) if varied else ["original", "streams"],
        "cap_s": 30 if varied else 90,
        "estimate_s": {
            "setup_and_conversion": 10,
            "warmup": 0,
            "interaction": 10 if varied else 25,
            "cleanup": 5,
        },
        "executables": executables,
        "versions": versions,
        "sha256": digests,
        "source_sha256": {
            str(p.relative_to(ROOT)): sha(p) for p in sources if p.is_file()
        },
        "site_ids": list(cases.CASES),
        "stream_ids": previous.STREAM_IDS,
        "normalization": sites.DIFFERENCES,
        "expected_pool": TARGETS,
        "mapping": {"original": "automatic", "streams": "--http-listen loopback"},
    }


if __name__ == "__main__":
    with patch.object(contracts, "plan", plan):
        contracts.main()
