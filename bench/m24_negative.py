"""Run packaged M24 CLI safety tests against both local checkers. Never start a server."""

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path

import m23_negative as prior
from m23_negative import APP, COLLISIONS, GOOD, ROOT, digest, read, require, save, site

CAP = 18
BASELINE = ROOT / "bench/results/m23/negative.json"
BLOCKED_EXAMPLE = ROOT / "examples/m23/Caddyfile.blocked"
PROMOTED = "health-timeout"
LEGACY = prior.cases()
ACTIVE = LEGACY.pop(PROMOTED)
OLD_RESULT = {
    "check_exit": 1,
    "convert_exit": 2,
    "status": "invalid",
    "validation": "failed",
    "validation_error": "check_rejected",
    "published": False,
}


def successes():
    # Each mapping gives path -> (interval, timeout, source of each).
    return {
        PROMOTED: (ACTIVE, {"*": [30000, 500, "caddy_default", "explicit"]}),
        "reordered": (
            ACTIVE.replace("health_uri /status", "health_timeout 0.5s").replace(
                "health_timeout 500ms", "health_uri /status"
            ),
            {"*": [30000, 500, "caddy_default", "explicit"]},
        ),
        "defaults": (
            ACTIVE.replace("health_timeout 500ms", ""),
            {"*": [30000, 5000, "caddy_default", "caddy_default"]},
        ),
        "two-pools": (
            site("""reverse_proxy /first 127.0.0.1:9050 {
    health_interval 0.05s
    health_uri /status
    health_timeout 1ms
}
reverse_proxy 127.0.0.1:9050 {
    health_timeout 1h
    health_uri /status
    health_interval 1m
}"""),
            {
                "/first": [50, 1, "explicit", "explicit"],
                "*": [60000, 3600000, "explicit", "explicit"],
            },
        ),
        "inactive": (site("reverse_proxy 127.0.0.1:9050"), {}),
    }


def rejected():
    return {
        **{
            key: (ACTIVE.replace("500ms", value), "probe_duration")
            for key, value in (
                ("zero", "0ms"),
                ("negative", "-1ms"),
                ("range", "3600001ms"),
                ("overflow", "18446744073709551616ms"),
                ("precision", "0.5ms"),
                ("unit", "500"),
            )
        },
        "duplicate": (
            ACTIVE.replace("500ms", "500ms\n health_timeout 1s"),
            "duplicate_probe_option",
        ),
        "misplaced": (site("health_timeout 500ms\n respond ok"), "probe_context"),
        "body": (
            ACTIVE.replace("500ms", "500ms\n health_body @SECRET@"),
            "probe_policy",
        ),
        "host-port": (ACTIVE.replace(":9050", ":80"), "probe_host_port"),
        "no-uri": (BLOCKED_EXAMPLE.read_text(), "probe_path_required"),
    }


def plan(hashes, paths):
    require(
        set(hashes) == set(paths) == {"cli", "old", "X"}
        and len(set(hashes.values())) == 3
        and all(re.fullmatch("[0-9a-f]{64}", h) for h in hashes.values()),
        "checker identities",
    )
    files = [
        Path(__file__).resolve(),
        Path(prior.__file__).resolve(),
        BASELINE,
        BLOCKED_EXAMPLE,
        ROOT / "scripts/kubio-migrate",
        *sorted(APP.glob("*.py")),
        APP / "rules.json",
        APP / "schema.json",
    ]
    return {
        "schema": "m24-negative-1",
        "cap_s": CAP,
        "estimate_s": {"setup": 1, "warmup": 0, "checks": 12, "cleanup": 1},
        "sha256": hashes,
        "executables": paths,
        "source_sha256": {str(p.relative_to(ROOT)): digest(p) for p in files},
        "prior_blocked": list(LEGACY),
        "new_blocked": {k: code for k, (_, code) in rejected().items()},
        "expected": {k: v for k, (_, v) in successes().items()},
        "io_failures": COLLISIONS,
        "positive_runs": 2,
        "old_checker": OLD_RESULT,
    }


def old_rejection(folder, args, deadline):
    # This case has only synthetic numeric settings, no credentials.
    source = folder / "Caddyfile"
    output = folder / "old.toml"
    report = folder / "old.json"
    before = prior.snapshot(folder)

    def attempt(command):
        left = deadline - time.monotonic()
        require(left > 0, "old checker budget")
        return subprocess.run(
            command,
            cwd=folder,
            capture_output=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=min(5, left),
        )

    direct = attempt([args.old, "check", "-c", folder / "kubio.toml"])
    require(
        b"unknown field" in direct.stderr and b"health_timeout_ms" in direct.stderr,
        "old key",
    )
    result = attempt(
        [
            args.cli,
            "convert",
            source,
            "--format",
            "json",
            "--kubio",
            args.old,
            "--report",
            report,
            "--out",
            output,
        ]
    )
    after = prior.snapshot(folder)
    after.pop(report.name)
    require(
        after == before
        and report.read_bytes() == result.stdout
        and stat.S_IMODE(report.stat().st_mode) == 0o600,
        "old checker modified files",
    )
    error = read(report)
    ok = read(folder / "migration.json")
    require(error["items"] == ok["items"], "old checker altered conversion")
    row = {key: error[key] for key in ("status", "validation", "validation_error")}
    row.update(
        check_exit=direct.returncode,
        convert_exit=result.returncode,
        published=output.exists(),
    )
    require(row == OLD_RESULT, "old checker not rejected")
    return row


def migrated(folder):
    config = tomllib.loads((folder / "kubio.toml").read_text())
    report = read(folder / "migration.json")
    timers = {
        s["target"]: s for item in report["items"] for s in item.get("settings", [])
    }
    pools = config.get("upstream", {})
    result = {}
    for route in config["site"][0]["route"]:
        if "upstream" not in route:
            require(not pools and "proxy" in route, "unexpected direct proxy")
            continue
        name = route["upstream"]
        pool = pools[name]
        require(
            pool["health_path"] == "/status" and "header_timeout_ms" not in pool,
            "scope",
        )
        keys = ["health_interval_ms", "health_timeout_ms"]
        fields = [timers[f"upstream.{name}.{key}"] for key in keys]
        values = [pool[k] for k in keys]
        require(values == [s["value"] for s in fields], "report/TOML timing mismatch")
        result[route.get("path", "*")] = [*values, *(s["source"] for s in fields)]
    require(len(result) == len(pools), "pool count")
    return result


def run(args, deadline):
    record = {"positive": [], "blocked": {}, "io_failures": {}, "migrated": {}}
    additions = {name: text for name, (text, _) in rejected().items()}
    jobs = [
        *(("blocked", name, text) for name, text in (LEGACY | additions).items()),
        *(("io_failures", name, GOOD) for name in COLLISIONS),
        *(("positive", "positive", GOOD) for _ in range(2)),
        *(("migrated", name, text) for name, (text, _) in successes().items()),
    ]
    for kind, name, template in jobs:
        try:
            with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as directory:
                folder = Path(directory)
                role = "positive" if kind == "migrated" else name
                row = prior.trial(folder, role, template, args, deadline)
                if kind == "positive":
                    record[kind].append(row)
                    continue
                if kind == "migrated":
                    row["timers"] = migrated(folder)
                    row["input"] = digest(folder / "Caddyfile")
                    if name == PROMOTED:
                        record["old_checker"] = old_rejection(folder, args, deadline)
                record[kind][name] = row
        except Exception as error:  # noqa: BLE001 - never echo arbitrary input or child output
            raise RuntimeError(f"{name} failed ({type(error).__name__})") from None
    return record


def summary(record):
    return {
        "blocked": len(record["blocked"]),
        "prior_blocked": len(LEGACY),
        "new_blocked": len(rejected()),
        "io_failures": len(record["io_failures"]),
        "positive_runs": len(record["positive"]),
        "migrated": len(record["migrated"]),
        "old_checker_rejected": int(record["old_checker"] == OLD_RESULT),
    }


def audit(record, seal):
    spec = seal["plan"]
    require(spec == record["plan"] == plan(spec["sha256"], spec["executables"]), "plan")
    require(
        0 < seal["dry_s"] < record["elapsed_s"] <= CAP
        and sum(spec["estimate_s"].values()) <= CAP,
        "time",
    )
    baseline = read(BASELINE)
    require(set(baseline["blocked"]) == {*LEGACY, PROMOTED}, "historical denominator")
    blocks = record["blocked"]
    require(set(blocks) == LEGACY.keys() | rejected().keys(), "blocked cases")
    for name in LEGACY:
        require(blocks[name] == baseline["blocked"][name], name)
    for key, code in spec["new_blocked"].items():
        row = blocks[key]
        require(
            row["exit"] == 2
            and row["status"] == "unsupported"
            and row["code"] == code
            and row["feature_ids"] == (["P15"] if key == "host-port" else ["P16"])
            and min(row["line"], row["column"]) >= 1,
            key,
        )
    require(
        (blocks["no-uri"]["line"], blocks["no-uri"]["column"]) == (6, 4),
        "example location",
    )
    require(record["io_failures"] == dict.fromkeys(COLLISIONS, 1), "collisions")
    first, second = record["positive"]
    require(
        first == second and set(first) == {"toml", "report", "inspect"}, "determinism"
    )
    results = record["migrated"]
    require(
        record["old_checker"] == OLD_RESULT and set(results) == set(successes()),
        "old checker or cases",
    )
    for key, (text, expected) in successes().items():
        row = results[key]
        require(
            row["input"] == hashlib.sha256(text.encode()).hexdigest()
            and row["timers"] == expected,
            key,
        )
    for row in (first, *results.values()):
        require(
            all(
                re.fullmatch("[a-f0-9]{64}", row[k])
                for k in ("toml", "report", "inspect")
            ),
            "digests",
        )
    require(results[PROMOTED]["toml"] == results["reordered"]["toml"], "timer order")
    require(record["summary"] == summary(record), "summary")
    return record["summary"]


def main():
    start = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("cli", "old", "kubio", "output", "audit"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.audit:
        print(
            json.dumps(
                audit(read(args.audit), read(args.audit.with_suffix(".plan.json")))
            )
        )
        return
    if not all((args.cli, args.old, args.kubio, args.output)):
        parser.error("require --cli --old --kubio --output")
    require(not args.output.exists(), "output exists")
    for key in ("old", "kubio", "cli"):
        setattr(args, key, getattr(args, key).resolve(strict=True))
    binaries = {"cli": args.cli, "X": args.kubio, "old": args.old}
    spec = plan(
        {k: digest(p) for k, p in binaries.items()},
        {k: str(p) for k, p in binaries.items()},
    )
    path = args.output.with_suffix(".plan.json")
    if args.dry_run:
        save(path, {"plan": spec, "dry_s": time.monotonic() - start})
        print(json.dumps(spec))
        return
    seal = read(path)
    require(seal["plan"] == spec, "dry run changed")
    row = run(args, start + CAP - seal["dry_s"] - 1)
    row.update(
        plan=spec,
        summary=summary(row),
        elapsed_s=time.monotonic() - start + seal["dry_s"],
    )
    save(args.output, row)
    print(json.dumps(audit(row, seal)))


if __name__ == "__main__":
    main()
