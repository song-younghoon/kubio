"""Offline packaged CLI gate. No server starts; check uses disposable paths."""

import argparse
import json
import os
import stat
import subprocess
import tempfile
import tomllib
from pathlib import Path

import jsonschema
import m23_negative
import m25_negative
from m26_model import ROOT, load, require, sha

SELECT = ["--probe-counting", "caddy-2.11.9"]
EXAMPLE = ROOT / "examples/m25/Caddyfile.blocked"
POLICY = "caddy_2_11_9"
ALLOWED = {
    "passes2": (2, 1),
    "fails2": (1, 2),
    "both": (3, 2),
    "mixed-fails": (1, 3),
    "mixed-passes": (3, 1),
    "max-count": (65535, 1),
}
TEMPLATES = m25_negative.PREVIOUS | {
    k: v for k, (v, _) in m25_negative.denied().items()
}
VALIDATOR = jsonschema.Draft202012Validator(load(ROOT / "scripts/migrate/schema.json"))
PREVIEW = jsonschema.Draft202012Validator(
    load(ROOT / "scripts/migrate/compare.schema.json")
)


def invoke(args, rc, private=()):
    done = subprocess.run(
        args, stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=5
    )
    require(done.returncode == rc, (args[1], done.returncode, rc))
    require(
        not any(s.encode() in done.stdout + done.stderr for s in private),
        "data exposure",
    )
    return done.stdout


def selected(files, folder, name, template):
    source = folder / "Caddyfile"
    text, private = m23_negative.fixture(template)
    source.write_bytes(text)
    target = folder / "pool.toml"
    expect = name in ALLOWED
    rc = 0 if expect else 2
    raw = invoke(
        [
            files["cli"],
            "convert",
            source,
            *SELECT,
            "--out",
            target,
            "--format",
            "json",
            "--kubio",
            files["X"],
        ],
        rc,
        private,
    )
    result = json.loads(raw)
    VALIDATOR.validate(result)
    require(
        source.read_bytes() == text
        and set(folder.iterdir()) == ({source, target} if expect else {source}),
        name,
    )
    if not expect:
        require(result["selection"]["mode"] == "blocked", name)
        return m23_negative.diagnostic(result, name)
    require(stat.S_IMODE(target.stat().st_mode) == 0o600, name)
    pool = tomllib.loads(target.read_text())["upstream"]["pool_1"]
    require(
        result["selection"]["mode"] == "policy"
        and result["selection"]["pools"] == ["pool_1"]
        and pool["health_counting"] == POLICY
        and result["validation"] == "passed",
        name,
    )
    row = {
        "passes": pool.get("health_passes", 1),
        "fails": pool.get("health_fails", 1),
        "exit": 0,
        "sha256": sha(target),
    }
    require((row["passes"], row["fails"]) == ALLOWED[name], name)
    return row


def example(files, folder):
    source = EXAMPLE
    prefix = [files["cli"], "inspect", source, "--format", "json"]
    results = {
        "blocked": json.loads(invoke(prefix, 2)),
        "selected": json.loads(invoke([*prefix, *SELECT], 0)),
    }
    results["compare"] = json.loads(
        invoke(
            [
                files["cli"],
                "compare",
                source,
                "--initial",
                "up",
                "--pool",
                "pool_1",
                "--sequence",
                "FFSSFSSS",
                "--format",
                "json",
            ],
            0,
        )
    )
    for name, key, rc in [("migration", "X", 0), ("old", "old", 2)]:
        target = folder / (name + ".toml")
        report = folder / (name + ".json")
        data = invoke(
            [
                files["cli"],
                "convert",
                source,
                *SELECT,
                "--kubio",
                files[key],
                "--out",
                target,
                "--report",
                report,
                "--format",
                "json",
            ],
            rc,
        )
        require(
            data == report.read_bytes()
            and stat.S_IMODE(report.stat().st_mode) == 0o600,
            name,
        )
        results[name] = json.loads(data)
        require(target.exists() == (rc == 0), name)
        if rc == 0:
            invoke([files[key], "check", "-c", target], 0)
            require(stat.S_IMODE(target.stat().st_mode) == 0o600, "example mode")
            old = subprocess.run(
                [files["old"], "check", "-c", target],
                capture_output=True,
                check=False,
                timeout=5,
            )
            require(
                old.returncode == 1
                and b"health_counting" in old.stderr
                and b"unknown field" in old.stderr,
                "M25 checker",
            )
            results["output_sha256"] = sha(target)
    return results


def plan(files):
    return {
        "sha256": {k: sha(v) for k, v in files.items()},
        "example_sha256": sha(EXAMPLE),
        "source_sha256": sha(Path(__file__)),
        "selection": SELECT,
        "changed": sorted(ALLOWED),
        "unchanged": sorted(TEMPLATES.keys() - ALLOWED.keys()),
        "expected_old": "check_rejected",
    }


def audit(raw):
    old = load(ROOT / "bench/results/m25/negative/negative.json")["blocked"]
    result = raw["cases"]
    require(
        len(result) == 67 and old.keys() == result.keys() == TEMPLATES.keys(),
        "negative coverage",
    )
    for k, v in result.items():
        if k in ALLOWED:
            require(v["exit"] == 0 and (v["passes"], v["fails"]) == ALLOWED[k], k)
        else:
            require(v == old[k], k)
    row = raw["example"]
    for k in ("blocked", "selected", "migration", "old"):
        VALIDATOR.validate(row[k])
    require(
        row["blocked"]["selection"]["mode"] == "blocked"
        and sorted(
            i["code"] for i in row["blocked"]["items"] if i["decision"] == "unsupported"
        )
        == ["probe_fails_semantics", "probe_passes_semantics"]
        and row["migration"] == row["selected"] | {"validation": "passed"}
        and row["migration"]["selection"]["mode"] == "policy"
        and row["old"]["validation_error"] == "check_rejected"
        and row["old"]["selection"]["mode"] == "blocked",
        "example",
    )
    PREVIEW.validate(row["compare"])
    require(row["compare"]["intervals"] == [[6, 7]], "preview")
    return {
        "selected": len(ALLOWED),
        "blocked": len(result) - len(ALLOWED),
        "M25_rejected": True,
        "unsafe_publications": 0,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("cli", "old", "kubio", "output", "audit"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.audit:
        raw = load(args.audit)
        require(raw["plan"] == load(args.audit.with_suffix(".plan.json")), "plan")
        print(json.dumps(audit(raw)))
        return
    files = {
        "cli": args.cli.resolve(),
        "old": args.old.resolve(),
        "X": args.kubio.resolve(),
    }
    spec = plan(files)
    seal = args.output.with_suffix(".plan.json")
    if args.dry_run:
        with seal.open("x") as f:
            json.dump(spec, f, indent=2, sort_keys=True)
        return
    require(load(seal) == spec and not args.output.exists(), "dry run")
    raw = {"plan": spec, "cases": {}}
    with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
        raw["example"] = example(files, Path(tmp))
        for i, (name, template) in enumerate(TEMPLATES.items()):
            folder = Path(tmp) / str(i)
            folder.mkdir()
            raw["cases"][name] = selected(files, folder, name, template)
    with args.output.open("x") as f:
        json.dump(raw, f, indent=2, sort_keys=True, ensure_ascii=False)
    print(json.dumps(audit(raw)))


if __name__ == "__main__":
    main()
