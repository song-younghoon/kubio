"""Plan, preserve and replay bounded M25 loopback trials."""

import argparse
import asyncio
import json
import time
from pathlib import Path

from m24_deadline import C_SHA, require, save, sha


def trial(paths, expected, execute, audit, *, compare=False):
    parser = argparse.ArgumentParser()
    for name in ("kubio", "output", "audit", *(["caddy"] if compare else [])):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    out = args.audit or args.output
    plan = out.with_suffix(".plan.json")
    if args.audit:
        identities = json.loads(plan.read_bytes())["sha256"]
    else:
        servers = {"X": args.kubio}
        if compare:
            servers["C"] = args.caddy
        identities = {arm: sha(binary) for arm, binary in servers.items()}
        require(not out.exists(), "fresh path")
    require(
        set(identities) == ({"C", "X"} if compare else {"X"})
        and identities.get("C", C_SHA) == C_SHA,
        "executables",
    )
    spec = {
        "sha256": identities,
        "sources": {Path(p).name: sha(Path(p)) for p in [__file__, *paths]},
        **expected,
    }
    if args.dry_run and not args.audit:
        save(plan, spec)
        print(json.dumps(spec))
        return
    require(spec == json.loads(plan.read_bytes()), "plan drift")
    if not args.audit:
        start = time.monotonic()
        data = {"plan_sha256": sha(plan), "runs": {}}
        try:
            asyncio.run(
                asyncio.wait_for(execute(servers, data["runs"]), spec["cap_s"] - 2)
            )
        finally:
            data["elapsed_s"] = time.monotonic() - start
            save(out, data)
    data = json.loads(out.read_bytes())
    require(
        0 < data["elapsed_s"] <= spec["cap_s"] and data["plan_sha256"] == sha(plan),
        "budget or plan",
    )
    print(json.dumps(audit(data["runs"]), sort_keys=True))
