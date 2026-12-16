"""Offline package exercise. Keep generated secrets in an owner-only temporary directory."""

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

from m26_model import ROOT, load, require, sha
from m26_selection import SELECT, VALIDATOR

EXAMPLE = ROOT / "examples/m27"
MAPPING = ["--http-listen", "127.0.0.1:18080"]
CASES = [
    "raw-forward",
    "changed-id",
    "other-placeholder",
    "interpolated",
    "bad-cost",
    "bad-second",
    "bad-name",
    "no-tls",
    "duplicate",
    "malformed",
    "wrong-algorithm",
    "duplicate-id",
    "conflict",
    "second-auth",
    "response-id",
]
PERMISSION = 0o600


def variants(raw, a, b):
    identity = "header_up X-Authenticated-User {http.auth.user.id}"
    result = [
        raw.replace("request_header -Authorization", ""),
        raw.replace(identity, "header_up X-Auth {http.auth.user.id}"),
        raw.replace("{http.auth.user.id}", "{http.auth.user.name}"),
        raw.replace("{http.auth.user.id}", "prefix-{http.auth.user.id}"),
        raw.replace(b[1], b[1][:4] + "31" + b[1][6:]),
        raw.replace(b[1], b[1][:-1]),
        raw.replace(b[0], b[0] + ":"),
        raw.replace("https://", "http://").replace("tls leaf.pem leaf.key", ""),
        raw.replace(b[0], a[0]),
        raw.replace(b[1], '"' + b[1]),
        raw.replace("bcrypt team", "argon2id team"),
        raw.replace(identity, identity + "\n            " + identity),
        raw.replace(
            identity, identity + "\n            header_up Authorization " + a[0]
        ),
        raw.replace(
            "request_header -Authorization",
            "basic_auth bcrypt {\n            "
            + " ".join(a)
            + "\n        }\n        request_header -Authorization",
        ),
        raw.replace(
            identity,
            identity
            + "\n            header_down X-Authenticated-User {http.auth.user.id}",
        ),
    ]
    require(raw not in result and len(set(result)) == len(CASES), "mutations")
    return dict(zip(CASES, result, strict=True))


def exercise(root, binaries):
    cli = binaries["cli"]
    base = root / "demo"
    subprocess.run(
        [sys.executable, "-B", EXAMPLE / "generate.py", base],
        timeout=10,
        check=True,
        capture_output=True,
    )
    source = base / "Caddyfile"
    raw = source.read_text()
    accounts = re.findall(r"^ +([a-f0-9]{24}) (\S{60})$", raw, re.MULTILINE)
    require(len(accounts) == 2, "accounts")
    private = [v.encode() for pair in accounts for v in pair]

    def scan(blob):
        require(not any(x in blob for x in private), "exposure")

    def run(args, code):
        proc = subprocess.run(args, capture_output=True, timeout=5, check=False)
        scan(proc.stdout + proc.stderr)
        require(proc.returncode == code, ("unexpected exit", args[1], proc.returncode))
        return proc.stdout

    def convert(path, label, exe, options=()):
        return [
            cli,
            "convert",
            path,
            *MAPPING,
            *options,
            "--format",
            "json",
            "--out",
            base / (label + ".toml"),
            "--report",
            base / (label + ".json"),
            "--kubio",
            exe,
        ]

    def inspect(path, options=(), code=0):
        run([cli, "inspect", path, *options], code)
        return json.loads(
            run([cli, "inspect", path, *options, "--format", "json"], code)
        )

    record = {
        "input_sha256": sha(source),
        "guards": {},
        "secret_hits": 0,
        "unsafe_publications": 0,
    }
    require(inspect(source, code=2)["status"] == "mapping_required", "mapping")
    result = inspect(source, MAPPING)
    VALIDATOR.validate(result)
    metadata = [x["auth"] for x in result["items"] if "auth" in x]
    require(len(metadata) == 1, "metadata")
    record["metadata"] = metadata[0]
    for name, exe, rc in [
        ("active", binaries["X"], 0),
        ("repeat", binaries["X"], 0),
        ("old", binaries["old"], 2),
    ]:
        report = run(convert(source, name, exe), rc)
        require(report == (base / (name + ".json")).read_bytes(), "report")
        info = json.loads(report)
        VALIDATOR.validate(info)
        out = base / (name + ".toml")
        if not rc:
            require(stat.S_IMODE(out.stat().st_mode) == PERMISSION, "mode")
            basic = tomllib.loads(out.read_text())["site"][0]["route"][0]["basic_auth"]
            require(
                [(r["user"], r["hash"]) for r in basic["users"]] == accounts, "exact"
            )
            record[name] = sha(out)
            run([exe, "check", "-c", out], 0)
        else:
            require(
                not out.exists() and info["validation_error"] == "check_rejected", "old"
            )
            record["M26"] = info["validation_error"]
    bad = variants(raw, *accounts)
    for n, (name, body) in enumerate(bad.items()):
        path = base / "Caddyfile.blocked"
        if not n:
            require(body.split() == path.read_text().split(), "blocked example")
            inspect(path, MAPPING, 2)
        else:
            path = base / "candidate"
            path.write_text(body)
        label = "case" + str(n)
        report = json.loads(run(convert(path, label, binaries["X"], SELECT), 2))
        VALIDATOR.validate(report)
        require(
            not (base / (label + ".toml")).exists()
            and report["selection"]["mode"] == "blocked",
            "unsafe",
        )
        blocked = [
            {
                "code": x["code"],
                "line": x["location"]["line"],
                "column": x["location"]["column"],
            }
            for x in report["items"]
            if x["decision"] in ("invalid", "unsupported")
        ]
        require(blocked, ("no blocker", name))
        record["guards"][name] = blocked
    run(convert(source, "active", binaries["X"]), 1)
    require(sha(base / "active.toml") == record["active"], "overwrite")
    link = base / "link.toml"
    link.symlink_to(base / "active.toml")
    run(convert(source, "link", binaries["X"]), 1)
    require(
        link.is_symlink()
        and sha(link) == record["active"]
        and not (base / "link.json").exists(),
        "link",
    )
    # Hold the child checker open while SIGTERM reaches the publisher.
    marker = root / "entered"
    checker = root / "checking"
    checker.write_text('#!/bin/sh\ntouch "' + str(marker) + '"\nexec sleep 8\n')
    checker.chmod(0o700)
    with subprocess.Popen(
        convert(source, "interrupt", checker),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        try:
            deadline = time.monotonic() + 3
            while (
                not marker.exists()
                and proc.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            require(marker.exists(), "interrupt")
            proc.terminate()
            out, err = proc.communicate(timeout=4)
            scan(out + err)
            require(proc.returncode == 1, "termination")
        finally:
            if proc.poll() is None:
                proc.kill()
    require(
        not list(base.glob("interrupt.*")) and not list(base.glob(".kubio-migrate-*")),
        "partial",
    )
    for report in base.glob("*.json"):
        scan(report.read_bytes())
        require(stat.S_IMODE(report.stat().st_mode) == PERMISSION, "report permissions")
    require(record["input_sha256"] == sha(source), "input changed")
    record["protections"] = [
        "mode",
        "unchanged",
        "symlink",
        "interruption",
        "old-checker",
    ]
    scan(json.dumps(record).encode())
    return record


def audit(row):
    require(
        row["metadata"]
        == {
            "algorithm": "bcrypt",
            "algorithm_source": "explicit",
            "realm_source": "explicit",
            "account_count": 2,
            "authorization_removed": True,
            "user_header": True,
        },
        "metadata",
    )
    require(
        row["active"] == row["repeat"]
        and row["M26"] == "check_rejected"
        and len(row["protections"]) == 5,
        "publication",
    )
    require(row["secret_hits"] == row["unsafe_publications"] == 0, "safety")
    require(
        set(row["guards"]) == set(CASES)
        and all(
            all(x["line"] >= 1 and x["column"] >= 1 for x in v) and v
            for v in row["guards"].values()
        ),
        "cases",
    )
    return {
        "denied_with_probe_selection": len(CASES),
        "publication": row["protections"],
        "secret_hits": 0,
        "unsafe_publications": 0,
    }


def main():
    p = argparse.ArgumentParser()
    for key in ("output", "old", "cli", "kubio", "audit"):
        p.add_argument("--" + key, type=Path)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    if a.audit:
        record = load(a.audit)
        require(record["plan_sha256"] == sha(a.audit.with_suffix(".plan.json")), "seal")
        print(json.dumps(audit(record)))
        return
    files = {"X": a.kubio.resolve(), "old": a.old.resolve(), "cli": a.cli.resolve()}
    spec = {
        "sha256": {k: sha(v) for k, v in files.items()},
        "executable": {k: str(v) for k, v in files.items()},
        "source": sha(Path(__file__)),
        "cases": CASES,
        "expect": "two hashes unchanged; no output on unsafe inputs, interruption, collisions or M26 rejection",
        "cap_s": 40,
        "estimate_s": 10,
    }
    seal = a.output.with_suffix(".plan.json")
    require(not a.output.exists(), "existing result")
    if a.dry_run:
        with seal.open("x") as f:
            json.dump(spec, f, indent=2)
        return
    require(spec == load(seal), "dry run")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
        record = exercise(Path(tmp), files)
    audit(record)
    record["plan_sha256"] = sha(seal)
    with a.output.open("x") as f:
        json.dump(record, f, indent=2)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001 - no exception text may leave this boundary
        # Never print diagnostic data from schema validators or external tools.
        trace = e.__traceback__
        while trace and trace.tb_next:
            trace = trace.tb_next
        sys.exit(
            f"guard failure {type(e).__name__} at {trace.tb_lineno if trace else 0}"
        )
