"""M25 zipapp policy and publication checks. No proxy or origin is started."""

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

import jsonschema
import m23_negative as io
import m24_negative as m24
from m23_negative import APP, COLLISIONS, GOOD, ROOT, digest, read, require, save, site

CAP = 26
BASELINE = ROOT / "bench/results/m24/negative/negative.json"
PREVIOUS = m24.LEGACY | {k: text for k, (text, _) in m24.rejected().items()}
SCHEMA = jsonschema.Draft202012Validator(read(APP / "schema.json"))
HEADER = "health_headers {\n            X-Probe @SECRET@\n            X-Region east\n        }"


def active(options):
    return site(
        "reverse_proxy 127.0.0.1:9050 {\n        "
        + options.replace("\nhealth_", "\n        health_")
        + "\n        health_uri /status\n    }"
    )


def allowed():
    # Explicit policy keys expected in the generated pool. Verify header
    # contents privately. No credential or value from that map is retained.
    return {
        "get": ("health_method GET", {"health_method": "GET"}),
        "head": ("health_method HEAD", {"health_method": "HEAD"}),
        "passes1": ("health_passes 1", {"health_passes": 1}),
        "fails1": ("health_fails 1", {"health_fails": 1}),
        "ones": (
            "health_fails 1\nhealth_passes 1",
            {"health_fails": 1, "health_passes": 1},
        ),
        "exact": ("health_status 200", {"health_status": "200"}),
        "family": ("health_status 2xx", {"health_status": "2xx"}),
        "redirect": ("health_status 3xx", {"health_status": "3xx"}),
        "headers": (HEADER, {}),
        "combined": (
            "health_status 204\nhealth_fails 1\n"
            + HEADER
            + "\nhealth_passes 1\nhealth_method HEAD",
            {
                "health_status": "204",
                "health_method": "HEAD",
                "health_passes": 1,
                "health_fails": 1,
            },
        ),
    }


def denied():
    items = {
        "passes2": ("health_passes 2", ["probe_passes_semantics"]),
        "fails2": ("health_fails 2", ["probe_fails_semantics"]),
        "both": (
            "health_fails 2\nhealth_passes 3",
            ["probe_fails_semantics", "probe_passes_semantics"],
        ),
        "mixed-fails": ("health_fails 3\nhealth_passes 1", ["probe_fails_semantics"]),
        "mixed-passes": ("health_passes 3\nhealth_fails 1", ["probe_passes_semantics"]),
        "max-count": ("health_passes 65535", ["probe_passes_semantics"]),
        "no-passes": ("health_passes 0", ["probe_threshold"]),
        "negative-fails": ("health_fails -1", ["probe_threshold"]),
        "decimal": ("health_fails 1.0", ["probe_threshold"]),
        "above-count": ("health_fails 65536", ["probe_threshold"]),
        "counter-overflow": ("health_passes 18446744073709551616", ["probe_threshold"]),
        "twice": ("health_method GET\nhealth_method HEAD", ["duplicate_probe_option"]),
        "unsafe-method": ("health_method POST", ["probe_method"]),
        "informational": ("health_status 103", ["probe_status"]),
        "low-status": ("health_status 199", ["probe_status"]),
        "high-status": ("health_status 600", ["probe_status"]),
        "unclear-status": ("health_status 2x", ["probe_status"]),
        "follow": ("health_follow_redirects", ["probe_policy"]),
        "other-port": ("health_port 9081", ["probe_policy"]),
        "request-body": ("health_request_body @SECRET@", ["probe_policy"]),
        "no-path-head": ("health_method HEAD", ["probe_path_required"]),
    }
    for name in [
        "Host",
        "Forwarded",
        "Authorization",
        "Cookie",
        "Connection",
        "Transfer-Encoding",
        "Content-Length",
        "X-Api-Key",
        "Bad:Name",
    ]:
        items["header-" + name] = (
            f"health_headers {{\n            {name} @SECRET@\n        }}",
            ["probe_header_name"],
        )
    for name, line, code in [
        (
            "duplicate",
            "X-Probe ok\n            x-probe @SECRET@",
            "duplicate_probe_header",
        ),
        ("multiple", "X-Probe one @SECRET@", "probe_header_shape"),
        ("dynamic", "X-Probe {host}", "probe_header_value"),
        ("comma", "X-Probe one,two", "probe_header_value"),
        ("overlong", "X-Probe " + "a" * 257, "probe_header_value"),
    ]:
        items["header-" + name] = (
            "health_headers {\n            " + line + "\n        }",
            [code],
        )
    result = {k: (active(options), codes) for k, (options, codes) in items.items()}
    text, codes = result["no-path-head"]
    result["no-path-head"] = (text.replace("        health_uri /status\n", ""), codes)
    return result


def plan(hashes, paths):
    common = m24.plan(hashes, paths)
    common["source_sha256"].update(
        {
            str(p.relative_to(ROOT)): digest(p)
            for p in (Path(__file__).resolve(), BASELINE)
        }
    )
    return {
        **common,
        "schema": "m25-negative-1",
        "cap_s": CAP,
        "estimate_s": {"setup": 1, "warmup": 0, "checks": 19, "cleanup": 1},
        "prior_blocked": list(PREVIOUS),
        "new_blocked": {k: v for k, (_, v) in denied().items()},
        "policy_success": {k: v for k, (_, v) in allowed().items()},
        "minimal_inputs": {k: denied()[k][0] for k in ["passes2", "fails2", "both"]},
        "old_key": "health_method",
    }


def reject_old(folder, args, deadline):
    """Ensure the v24 checker cannot be placated by dropping the new option."""
    before = io.snapshot(folder)
    config = folder / "kubio.toml"
    report = folder / "old.json"
    out = folder / "old.toml"
    direct = subprocess.run(
        [args.old, "check", "-c", config],
        cwd=folder,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=min(5, deadline - time.monotonic()),
    )
    require(
        direct.returncode == 1
        and b"unknown field" in direct.stderr
        and b"health_method" in direct.stderr,
        "M24 should explicitly reject health_method",
    )
    attempt = subprocess.run(
        [
            args.cli,
            "convert",
            folder / "Caddyfile",
            "--out",
            out,
            "--report",
            report,
            "--format",
            "json",
            "--kubio",
            args.old,
        ],
        cwd=folder,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=min(5, deadline - time.monotonic()),
    )
    require(
        attempt.returncode == 2
        and attempt.stderr
        == b"kubio-migrate: verify local files and Kubio settings, then retry.\n",
        "old checker diagnostic",
    )
    machine = attempt.stdout
    after = io.snapshot(folder)
    after.pop(report.name)
    require(
        after == before
        and report.read_bytes() == machine
        and stat.S_IMODE(report.stat().st_mode) == 0o600,
        "previous checker output",
    )
    result = read(report)
    require(
        result["items"] == read(folder / "migration.json")["items"], "checker fallback"
    )
    return {
        "check_exit": 1,
        "convert_exit": 2,
        "published": out.exists(),
        **{k: result[k] for k in ("validation", "validation_error", "status")},
    }


def trace(folder):
    report = read(folder / "migration.json")
    require(SCHEMA.is_valid(report), "schema")
    return report["items"]


def policy(folder, label):
    text = (folder / "Caddyfile").read_text()
    cfg = tomllib.loads((folder / "kubio.toml").read_text())
    (pool,) = cfg["upstream"].values()
    expected = allowed()[label][1]
    require(
        {
            k: v
            for k, v in pool.items()
            if k.startswith("health_")
            and k
            not in (
                "health_path",
                "health_interval_ms",
                "health_timeout_ms",
                "health_headers",
            )
        }
        == expected,
        "TOML settings",
    )
    if "health_headers" in text:
        secret = text.split("X-Probe ", 1)[1].split()[0]
        require(
            pool["health_headers"] == {"X-Probe": secret, "X-Region": "east"}
            and secret not in (folder / "migration.json").read_text(),
            "header preservation",
        )
    else:
        require("health_headers" not in pool, "unexpected headers")
    fields = []
    for item in trace(folder):
        for setting in item.get("settings", []):
            target = setting["target"].removeprefix("upstream.pool_1.")
            if target in ("health_interval_ms", "health_timeout_ms", "health_path"):
                continue
            require(
                "P16" in item["feature_ids"]
                and item["site"] == "example.test"
                and item["path"] == "*",
                "P16 scope",
            )
            if target.startswith("health_headers."):
                require(setting["value"] == "[redacted]", "header diagnostic")
            loc = item["location"]
            fields.append(
                {
                    "line": loc["line"],
                    "column": loc["column"],
                    "option": item.get("probe_option"),
                    **setting,
                }
            )
    return fields


def validation_errors(folder):
    return [
        {
            "code": i["code"],
            "option": i.get("probe_option"),
            "line": i["location"]["line"],
            "column": i["location"]["column"],
            "ids": i["feature_ids"],
        }
        for i in trace(folder)
        if i["decision"] in ("invalid", "unsupported")
    ]


def run(args, deadline):
    result = {
        "blocked": {},
        "details": {},
        "io_failures": {},
        "positive": [],
        "migrated": {},
        "policy": {},
    }
    jobs = [
        *(("blocked", name, text) for name, text in PREVIOUS.items()),
        *(("blocked", name, text) for name, (text, _) in denied().items()),
        *(("io_failures", name, GOOD) for name in COLLISIONS),
        *(("positive", "positive", GOOD) for _ in range(2)),
        *(("migrated", name, text) for name, (text, _) in m24.successes().items()),
        *(("policy", name, active(text)) for name, (text, _) in allowed().items()),
    ]
    for kind, name, template in jobs:
        try:
            with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
                folder = Path(tmp)
                role = "positive" if kind in ("migrated", "policy") else name
                row = io.trial(folder, role, template, args, deadline)
                if kind == "positive":
                    result[kind].append(row)
                    continue
                if kind == "migrated":
                    row.update(
                        input=digest(folder / "Caddyfile"), timers=m24.migrated(folder)
                    )
                elif kind == "policy":
                    row.update(
                        settings=policy(folder, name), timers=m24.migrated(folder)
                    )
                    if name == "head":
                        result["old_checker"] = reject_old(folder, args, deadline)
                elif kind == "blocked" and name not in PREVIOUS:
                    result["details"][name] = validation_errors(folder)
                result[kind][name] = row
        except Exception as exc:  # noqa: BLE001 - never expose the source or process output
            raise RuntimeError(f"{kind}/{name}: {type(exc).__name__}") from None
    return result


def check_policy(label, row):
    options, explicit = allowed()[label]
    lines = active(options).splitlines()
    defaults = {
        "health_method": "GET",
        "health_status": "2xx",
        "health_fails": 1,
        "health_passes": 1,
        "health_headers": "[none]",
    }
    expected = defaults | explicit
    if "health_headers" in options:
        del expected["health_headers"]
        expected.update(
            {
                "health_headers.X-Probe": "[redacted]",
                "health_headers.X-Region": "[redacted]",
            }
        )
    fields = row["settings"]
    prefix = "upstream.pool_1."
    require(
        len(fields) == len(expected)
        and {s["target"] for s in fields} == {prefix + k for k in expected},
        label,
    )
    for field in fields:
        key = field["target"].removeprefix(prefix)
        name, _, header = key.partition(".")
        configured = name in explicit or bool(header)
        origin = (header or name) if configured else "health_uri"
        source = next(text for text in lines if text.strip().startswith(origin + " "))
        require(
            field["value"] == expected[key]
            and field["source"] == ("explicit" if configured else "caddy_default")
            and field.get("emitted", True) == configured
            and field["option"] == (name if configured else None)
            and field["line"] == 1 + lines.index(source)
            and field["column"] == 1 + source.index(origin),
            label,
        )
    require(row["timers"] == m24.successes()["defaults"][1], "timer defaults")


def check_denied(name, row, errors):
    text, expected = denied()[name]
    lines = text.splitlines()
    require(
        row["exit"] == 2
        and row["status"] == "unsupported"
        and row["feature_ids"] == ["P16"],
        name,
    )
    if name.startswith("header-"):
        expected = ["probe_headers", *expected]
    require([e["code"] for e in errors] == expected, name)
    for error in errors:
        line = lines[error["line"] - 1]
        option = "health_headers" if name.startswith("header-") else line.split()[0]
        if error["code"] == "probe_policy":
            # Legacy body/address/redirect blocks predate the per-option trace.
            require(
                option
                in ("health_follow_redirects", "health_port", "health_request_body"),
                name,
            )
            option = None
        require(
            error["option"] == option
            and error["ids"] == ["P16"]
            and 0 < error["column"] <= len(line),
            name,
        )
        if error["code"].endswith("_semantics"):
            require(error["column"] == line.index(line.split()[1]) + 1, name)


def audit(raw, seal):
    spec = seal["plan"]
    require(raw["plan"] == spec == plan(spec["sha256"], spec["executables"]), "plan")
    require(
        0 < seal["dry_s"] < raw["elapsed_s"] <= CAP
        and sum(spec["estimate_s"].values()) <= CAP,
        "time",
    )
    saved = read(BASELINE)["blocked"]
    blocked = raw["blocked"]
    require(
        PREVIOUS.keys() == saved.keys()
        and len(saved) == 32
        and all(blocked[k] == v for k, v in saved.items()),
        "M24 rejection",
    )
    require(
        blocked.keys() == PREVIOUS.keys() | denied().keys()
        and raw["details"].keys() == denied().keys(),
        "complete rejections",
    )
    for k, errors in raw["details"].items():
        check_denied(k, blocked[k], errors)
    require(
        raw["io_failures"] == dict.fromkeys(COLLISIONS, 1)
        and raw["old_checker"] == m24.OLD_RESULT,
        "publication",
    )
    first, second = raw["positive"]
    require(
        first == second and set(first) == {"toml", "report", "inspect"}, "determinism"
    )
    prior = raw["migrated"]
    require(
        prior.keys() == m24.successes().keys()
        and raw["policy"].keys() == allowed().keys(),
        "positive coverage",
    )
    for name, (text, timers) in m24.successes().items():
        require(
            prior[name]["timers"] == timers
            and prior[name]["input"] == hashlib.sha256(text.encode()).hexdigest(),
            name,
        )
    require(prior[m24.PROMOTED]["toml"] == prior["reordered"]["toml"], "reordered")
    for name, row in raw["policy"].items():
        check_policy(name, row)
    for row in (first, *prior.values(), *raw["policy"].values()):
        require(all(re.fullmatch("[0-9a-f]{64}", row[k]) for k in first), "digests")
    return {
        "blocked": len(blocked),
        "prior_blocked": len(saved),
        "new_blocked": len(raw["details"]),
        "positive_runs": len(raw["positive"]),
        "migrated": len(prior),
        "policy": len(raw["policy"]),
        "io_failures": len(COLLISIONS),
        "old_checker_rejected": 1,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for opt in ("cli", "old", "kubio", "output", "audit"):
        parser.add_argument("--" + opt, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.audit:
        result = read(args.audit)
        summary = audit(result, read(args.audit.with_suffix(".plan.json")))
        require(result["summary"] == summary, "stale summary")
        print(json.dumps(summary))
        return
    if not all((args.output, args.cli, args.old, args.kubio)):
        parser.error("--output, --cli, --old and --kubio required")
    start = time.monotonic()
    for k in ("cli", "kubio", "old"):
        setattr(args, k, getattr(args, k).resolve(strict=True))
    require(not args.output.exists(), "new output")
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
    require(spec == seal["plan"], "dry run first")
    raw = run(args, start + CAP - seal["dry_s"] - 1)
    raw.update(plan=spec, elapsed_s=time.monotonic() - start + seal["dry_s"])
    try:
        raw["summary"] = audit(raw, seal)
    finally:
        save(args.output, raw)
    print(json.dumps(raw["summary"]))


if __name__ == "__main__":
    main()
