"""Score both original M22 Caddyfiles and, separately, the M23 variations.

Use a private copy of the Caddy inputs, public assets and test modules only.
The M23 server lifecycle, requests and response oracles are reused unchanged.
Only the input supplier and the conversion callback are replaced for the trial.
"""

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
from pathlib import Path
from unittest.mock import patch

import m22_sites as sites
import m22_sites_cases as cases
import m22_streams as streams
import m23_contract_variants as variants
import m23_contracts as previous
from m22_streams import require, sha
from m23_contracts import read, write

import tls

ROOT = Path(__file__).resolve().parents[1]
CONVERT = previous.convert
SCHEMA = "kubio.migrate.v1"
TARGETS = {"health_path": "/health", "health_interval_ms": 50, "health_timeout_ms": 500}


def fixture(name, port, origins):
    # The historical variant generator omitted P16. Reuse only its expected
    # responses and asset directory. All inputs start from the full Caddyfile.
    source = sites.render("C", port, origins)
    if name == "original":
        return source, "public", cases.CASES
    _, folder, expected = variants.fixture(name, port, origins)
    _, old, new = variants.VARIANTS[name]
    for key, value in origins.items():
        old = old.replace(f"@{key}@", str(value))
        new = new.replace(f"@{key}@", str(value))
    if old:
        require(old in source, "missing variant input")
        source = source.replace(old, new)
    return source, folder, expected


def plan(digests, executables, versions, varied):
    require(
        set(digests) == set(executables) == set(versions) == {"C", "X", "cli"}
        and all(re.fullmatch("[0-9a-f]{64}", s) for s in digests.values())
        and digests["C"] == streams.C_SHA
        and versions["C"] == "v2.11.9"
        and versions["cli"] == f"kubio-migrate M24 ({SCHEMA})"
        and re.fullmatch(r"kubio [0-9]+[.][0-9]+[.][0-9]+", versions["X"]),
        "reference version or binary",
    )
    sources = [
        Path(__file__),
        *(Path(m.__file__) for m in (sites, cases, streams, previous, variants, tls)),
        sites.HERE / "Caddyfile.in",
        streams.SITE / "Caddyfile.in",
        *sorted((sites.HERE / "public").rglob("*")),
    ]
    return {
        "schema": "m24-contracts-1",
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


def verify_pool(row, text):
    pool = row["pool"]
    require(
        {k: pool[k] for k in TARGETS} == TARGETS
        and pool["balance"] == "round_robin"
        and "header_timeout_ms" not in pool
        and len(row["diagnostics"]) == 3,
        "wrong pool settings",
    )
    for key, value in TARGETS.items():
        target = f"upstream.{row['pool_name']}.{key}"
        (item,) = [i for i in row["diagnostics"] if target in i["targets"]]
        loc = item["location"]
        option = {
            "health_path": "health_uri /health",
            "health_interval_ms": "health_interval 50ms",
            "health_timeout_ms": "health_timeout 500ms",
        }[key]
        start = text.index(option)
        require(
            text.count(option) == 1
            and (loc["start"], loc["end"]) == (start, start + len(option))
            and loc["line"] == text[:start].count("\n") + 1
            and loc["column"] == start - text.rindex("\n", 0, start)
            and item["site"] == "rules.test"
            and item["path"] == "/pool"
            and ("P16" if key == "health_timeout_ms" else "P15") in item["feature_ids"]
            and item["reason"]
            and {"target": target, "source": "explicit", "value": value}
            in item["settings"],
            "incorrect P15/P16 trace",
        )


class Blocked(Exception):
    """An unexpected conversion block has its own outcome in the case ledger."""


def convert(files, source, out, expected, options=(), secret=()):
    original = sha(source)
    inspect = subprocess.run(
        [files["cli"], "inspect", source, "--format", "json", *options],
        capture_output=True,
        cwd=source.parent,
        check=False,
        timeout=5,
    )
    previous.protected(inspect.stdout + inspect.stderr, secret)
    report = json.loads(inspect.stdout)
    require(
        not inspect.stderr
        and report["schema"] == SCHEMA
        and report["file"] == source.name
        and report["validation"] == "not_run"
        and sha(source) == original,
        "unsafe inspection",
    )
    if inspect.returncode == 2 and expected == "ready":
        raise Blocked
    require(
        inspect.returncode == (0 if expected == "ready" else 2)
        and report["status"] == expected,
        "unexpected inspection",
    )
    row = CONVERT(files, source, out, expected, options, secret)
    row["inspect"] = {
        "exit": inspect.returncode,
        "status": report["status"],
        "sha256": hashlib.sha256(inspect.stdout).hexdigest(),
    }
    require(
        row["input_sha256"] == original
        and read(out.with_suffix(".json"))
        == report | {"validation": row["validation"]},
        "analysis changed during conversion",
    )
    if expected != "ready":
        return row
    row["check_sha256"] = sha(out)
    previous.command(
        files["X"], ["check", "-c", out.name], os.environ.copy(), out.parent
    )
    require(row["check_sha256"] == sha(out) == row["toml_sha256"], "checker drift")
    config = tomllib.loads(out.read_text())
    if source.name == "Caddyfile":
        (site,) = [s for s in config["site"] if s["host"] == "rules.test"]
        (route,) = [r for r in site["route"] if r.get("path") == "/pool"]
        row["pool_name"] = route["upstream"]
        row["pool"] = config["upstream"][route["upstream"]]
        row["diagnostics"] = [
            i for i in report["items"] if {"P15", "P16"}.intersection(i["feature_ids"])
        ]
        verify_pool(row, source.read_text())
        if not options:
            # An explicit root mapping to the same public directory must yield
            # identical installed bytes. The actual server uses the automatic one.
            root = next(
                r["files"]["root"]
                for s in config["site"]
                for r in s["route"]
                if "files" in r
            )
            require(Path(root).parent == source.parent, "unexpected static root")
            mapped = convert(
                files, source, out.with_name("mapped.toml"), expected, ("--root", root)
            )
            require(mapped["toml_sha256"] == row["toml_sha256"], "mapping changed site")
            row["mapped"] = mapped
    else:
        row["listener"] = config["server"]["http_listen"]
        require(
            options == ("--http-listen", row["listener"])
            and not any(
                k.startswith("health_")
                for p in config.get("upstream", {}).values()
                for k in p
            ),
            "unexpected stream listener or probe",
        )
    return row


def check_report(row):
    inspect = row["inspect"]
    require(
        inspect["status"] == row["status"]
        and inspect["exit"] == row["exit"]
        and all(
            re.fullmatch("[a-f0-9]{64}", v)
            for v in (inspect["sha256"], row["report_sha256"], row["input_sha256"])
        ),
        "invalid report",
    )
    if row["status"] == "ready":
        require(
            row["exit"] == 0
            and row["validation"] == "passed"
            and row["mode"] == 0o600
            and row["repeat_sha256"] == row["check_sha256"] == row["toml_sha256"]
            and re.fullmatch("[a-f0-9]{64}", row["toml_sha256"]),
            "unchecked output",
        )


def score(name, data):
    if name == "streams":
        for gen in ("v1", "v2"):
            for mode in ("auto", "mapped"):
                check_report(data["generations"][gen][mode])
            require(
                data["generations"][gen]["mapped"]["listener"]
                == f"{previous.IP}:{data['runs']['X']['ports']['HTTP']}",
                "unverified loopback mapping",
            )
        return previous.score(name, data)
    main = data["conversion"]
    text, _, _ = fixture(name, data["port"], data["origins"])
    for row in (main, main["mapped"]):
        check_report(row)
        verify_pool(row, text)
        require(
            row["input_sha256"] == sites.sha(text.encode())
            and row["toml_sha256"] == main["toml_sha256"]
            and row["pool"]["targets"]
            == [f"http://127.0.0.1:{data['origins'][key]}" for key in "AB"],
            "wrong site or target",
        )
    with patch.object(previous, "fixture", fixture):
        matrix = previous.score_sites(name, data)
    return {
        case: {**values, "status": "passed" if all(values.values()) else "failed"}
        for case, values in matrix.items()
    }


def trial(files, name):
    data = {}
    with (
        tempfile.TemporaryDirectory(
            dir=os.environ["KUBIO_WORK"], prefix="d."
        ) as folder,
        patch.object(previous, "fixture", fixture),
        patch.object(previous, "convert", convert),
    ):
        if name == "streams":
            previous.streams_pair(Path(folder), files, data)
        else:
            previous.sites_pair(Path(folder), files, name, data)
    return data


def execute(output, files, spec, start):
    results = {}
    raw = {"plan_sha256": sha(output.with_suffix(".plan.json")), "results": results}

    def expire(*_):
        raise TimeoutError

    deadline = spec["cap_s"] - spec["dry_s"] - 3
    remaining = deadline - (time.monotonic() - start)
    require(remaining > 0, "trial deadline")
    old = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, remaining)
    try:
        for name in spec["tests"]:
            mark = time.monotonic()
            result = results[name] = {}
            try:
                result["data"] = trial(files, name)
                result["cases"] = score(name, result["data"])
            except Exception as error:  # noqa: BLE001 - never persist raw exceptions
                frames = traceback.extract_tb(error.__traceback__)
                result["failure"] = {
                    "kind": type(error).__name__,
                    "where": [f"{Path(f.filename).name}:{f.lineno}" for f in frames],
                }
                ids = (
                    previous.STREAM_IDS
                    if name == "streams"
                    else list(cases.CASES)
                    if name == "original"
                    else [variants.VARIANTS[name][0]]
                )
                status = (
                    "blocked"
                    if isinstance(error, Blocked)
                    else "failed"
                    if "data" in result
                    else "not_run"
                )
                result["cases"] = {k: {"status": status} for k in ids}
                if time.monotonic() - start >= deadline:
                    break
            finally:
                result["elapsed_s"] = time.monotonic() - mark
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        raw["summary"] = previous.summary(results)
        raw["elapsed_s"] = time.monotonic() - start + spec["dry_s"]
        write(output, raw)


def audit(output):
    raw = read(output)
    seal = output.with_suffix(".plan.json")
    spec = read(seal)
    require(
        spec
        == plan(spec["sha256"], spec["executables"], spec["versions"], spec["variants"])
        | {"dry_s": spec["dry_s"]}
        and sha(seal) == raw["plan_sha256"]
        and 0 < spec["dry_s"] < raw["elapsed_s"] <= spec["cap_s"]
        and list(raw["results"]) == spec["tests"]
        and raw["summary"] == previous.summary(raw["results"]),
        "input drift, missing results or deadline",
    )
    print(json.dumps(raw["summary"]))
    for name, result in raw["results"].items():
        require("failure" not in result, "trial error")
        require(result["cases"] == score(name, result["data"]), "stale verdict")
        require(
            all(row["status"] == "passed" for row in result["cases"].values()),
            "contract failed",
        )


def main():
    start = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--audit", type=Path)
    mode.add_argument("--output", type=Path)
    parser.add_argument("--cli", type=Path)
    parser.add_argument("--kubio", type=Path)
    parser.add_argument("--caddy", type=Path, default=Path("/usr/bin/caddy"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--variants", action="store_true")
    args = parser.parse_args()
    require(__debug__, "assertions required")
    if args.audit:
        return audit(args.audit)
    require(
        args.kubio
        and args.cli
        and not args.output.exists()
        and not any((ROOT / "examples/m22").rglob("*.toml*")),
        "new output and isolated fixture copy without TOML required",
    )
    files = {
        "C": args.caddy.resolve(),
        "X": args.kubio.resolve(),
        "cli": args.cli.resolve(),
    }
    digests = {key: sha(p) for key, p in files.items()}
    require(digests["C"] == streams.C_SHA, "reference checksum")
    versions = {}
    for key, binary in files.items():
        version = subprocess.check_output(
            [binary, "version" if key == "C" else "--version"],
            text=True,
            timeout=3,
            stderr=subprocess.DEVNULL,
        ).strip()
        versions[key] = version.split()[0] if key == "C" else version
    expected = plan(
        digests, {k: str(p) for k, p in files.items()}, versions, args.variants
    )
    seal = args.output.with_suffix(".plan.json")
    if args.dry_run:
        expected["dry_s"] = time.monotonic() - start
        write(seal, expected)
        print(json.dumps(expected["estimate_s"]))
        return
    expected["dry_s"] = read(seal)["dry_s"]
    require(read(seal) == expected, "run --dry-run with identical arguments")
    execute(args.output, files, expected, start)
    audit(args.output)


if __name__ == "__main__":
    try:
        main()
    except Exception as failure:  # noqa: BLE001 - secret boundary
        print("M24 contract audit failed", type(failure).__name__, file=sys.stderr)
        sys.exit(1)
