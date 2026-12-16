"""Sealed offline A03 zipapp guard. Disposable TLS files, no listening sockets."""

import argparse
import json
import os
import secrets
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

from m26_model import ROOT, load, require, sha
from m26_selection import EXAMPLE, PREVIEW, SELECT, VALIDATOR

sys.path.insert(0, str(ROOT / "tests"))
import tls

TEMPLATE = ROOT / "examples/m28/Caddyfile.in"
MAPPING = ["--http-listen", "127.0.0.1:18080"]
SESSION = ["--auth-input", "session"]
PAIRS = {
    "Remote-User": "X-Authenticated-User",
    "Remote-Groups": "X-Authenticated-Groups",
}
PROTECTIONS = [
    "0600",
    "unchanged",
    "symlink",
    "interruption",
    "cleanup",
    "retry",
    "old-checker",
]
MARKER = "SYNTHETIC"
VERIFY = "uri /verify"
TARGET = "forward_auth 127.0.0.1:9191"
PROXY = "reverse_proxy 127.0.0.1:9101"
COPY = (
    "copy_headers Remote-User>X-Authenticated-User Remote-Groups>X-Authenticated-Groups"
)
# name -> literal to replace, replacement, mandatory blocking diagnostic
DENY = {
    "dynamic-target": (TARGET, "forward_auth {host}:9191", "session_target"),
    "multiple-targets": (TARGET, TARGET + " 127.0.0.1:9192", "session_target"),
    "transport": (TARGET, "forward_auth https://127.0.0.1:9191", "session_target"),
    "no-uri": (VERIFY, "", "session_uri"),
    "dynamic-uri": (VERIFY, "uri /{uri}", "session_uri"),
    "query": (VERIFY, VERIFY + "?ticket=" + MARKER, "session_uri"),
    "two-uris": (VERIFY, VERIFY + "\n uri /check", "session_option"),
    "extra-input": (VERIFY, VERIFY + "\n header_up Cookie " + MARKER, "session_option"),
    "duplicate": (COPY, "copy_headers Remote-User REMOTE-USER", "session_copy"),
    "alias": (COPY, "copy_headers Remote-User>X_Authenticated-User", "session_copy"),
    "many-to-one": (
        COPY,
        "copy_headers Remote-User Remote-Groups>Remote-User",
        "session_copy",
    ),
    "groups-only": (COPY, "copy_headers Remote-Groups", "session_copy"),
    "credentials": (COPY, "copy_headers Authorization>Remote-User", "session_copy"),
    "routing": (COPY, "copy_headers Remote-User>Host", "session_copy"),
    "framing": (COPY, "copy_headers Remote-User>Content-Length", "session_copy"),
    "bad-block": (
        COPY,
        "copy_headers {\n Remote-User\n " + MARKER + "\n}",
        "session_copy",
    ),
    "raw-token": ("request_header -Authorization", "", "session_strip"),
    "raw-cookie": ("request_header -Cookie", "", "session_strip"),
    "replace-identity": (
        PROXY,
        PROXY + " {\n header_up Remote-User " + MARKER + "\n}",
        "session_proxy",
    ),
    "replace-cookie": (
        PROXY,
        PROXY + " {\n header_up Cookie " + MARKER + "\n}",
        "session_proxy",
    ),
    "redirect": (PROXY, "redir /auth?token=" + MARKER + " 307", "session_strip"),
    "rewrite": (PROXY, "rewrite * /public\n " + PROXY, "session_strip"),
    "wrong-order": (TARGET, "request_header -Cookie\n " + TARGET, "session_scope"),
    "second-site": (
        None,
        "\nhttps://second.test:18443 {\n bind 127.0.0.1\n tls leaf.pem leaf.key\n respond ok\n}\n",
        "session_scope",
    ),
}


def source():
    return (
        TEMPLATE.read_text()
        .replace("@TLS@", "18443")
        .replace("@AUTH@", "9191")
        .replace("@ORIGIN@", "9101")
    )


def variants(secret):
    raw = source()
    cases = {}
    for name, (old, new, _) in DENY.items():
        if old is None:
            body = raw + new
        else:
            require(raw.count(old) == 1, "anchor")
            body = raw.replace(old, new.replace(MARKER, secret))
        require(body != raw and body not in cases.values(), "mutation")
        cases[name] = body
    return cases


def exercise(root, files):
    tls.openssl(root)
    src = root / "Caddyfile"
    src.write_text(source())
    cli = files["cli"]
    secret = secrets.token_hex(24)
    private = [secret.encode(), (root / "leaf.key").read_bytes().splitlines()[1]]
    record = {
        "input_sha256": sha(src),
        "secret_hits": 0,
        "unsafe_publications": 0,
        "guards": {},
    }

    def scan(data):
        require(not any(word in data for word in private), "private data")

    def run(args, code=0):
        p = subprocess.run(
            args, timeout=6, stdin=subprocess.DEVNULL, capture_output=True, check=False
        )
        scan(p.stdout + p.stderr)
        require(p.returncode == code, "unexpected exit")
        return p.stdout

    def command(label, checker, options):
        return [
            cli,
            "convert",
            src,
            *MAPPING,
            *options,
            "--format",
            "json",
            "--kubio",
            checker,
            "--out",
            root / (label + ".toml"),
            "--report",
            root / (label + ".json"),
        ]

    def convert(label, rc=0, *, checker=files["X"], options=SESSION):
        raw = run(command(label, checker, options), rc)
        log = root / (label + ".json")
        cfg = root / (label + ".toml")
        require(
            raw == log.read_bytes() and stat.S_IMODE(log.stat().st_mode) == 0o600,
            "report",
        )
        info = json.loads(raw)
        VALIDATOR.validate(info)
        require(info["selection"]["mode"] == ("blocked" if rc else "policy"), "choice")
        if rc:
            require(not cfg.exists(), "publication")
        else:
            require(stat.S_IMODE(cfg.stat().st_mode) == 0o600, "mode")
            scan(cfg.read_bytes())
            require(info["validation"] == "passed", "check")
            require(
                tomllib.loads(cfg.read_text())["site"][0]["route"][0]["forward_auth"]
                == {
                    "url": "http://127.0.0.1:9191/verify",
                    "strip_credentials": True,
                    "copy_headers": PAIRS,
                },
                "policy",
            )
            run([checker, "check", "-c", cfg])
            record[label] = sha(cfg)
        return info

    record["version"] = run([cli, "--version"]).decode().strip()
    require(b"--auth-input session" in run([cli, "inspect", src, *MAPPING], 2), "fix")
    require(
        b"X-Forwarded-Uri" in run([cli, "inspect", src, *MAPPING, *SESSION]), "fields"
    )
    denied = convert("default", 2, options=SELECT)
    require(denied["validation"] == "not_run", "default validation")
    record["default"] = [
        i["code"] for i in denied["items"] if i["decision"] == "unsupported"
    ]
    auth = convert("active")
    (record["profile"],) = [
        r["forward_auth"] for r in auth["items"] if "forward_auth" in r
    ]
    convert("repeat", options=[*SESSION, *SELECT])
    record["old"] = convert("old", 2, checker=files["old"])["validation_error"]
    record["compare"] = {}
    for name, path, rc in (("auth", src, 2), ("probe", EXAMPLE, 0)):
        report = json.loads(
            run(
                [
                    cli,
                    "compare",
                    path,
                    "--initial",
                    "up",
                    "--sequence",
                    "FFSSFSSS",
                    "--format",
                    "json",
                ],
                rc,
            )
        )
        PREVIEW.validate(report)
        record["compare"][name] = report.get("intervals", report["status"])
    run(command("active", files["X"], SESSION), 1)
    link = root / "link.toml"
    link.symlink_to(root / "active.toml")
    run(command("link", files["X"], SESSION), 1)
    require(
        link.is_symlink()
        and not (root / "link.json").exists()
        and sha(link) == record["active"],
        "symlink or overwrite",
    )
    require(sha(src) == record["input_sha256"], "immutable")
    # Block a checker while the candidate is still staged. No final name
    # may exist before check finishes or after the publisher is interrupted.
    marker = root / "entered"
    checker = root / "slow"
    checker.write_text('#!/bin/sh\ntouch "$(dirname "$0")/entered"\nexec sleep 8\n')
    checker.chmod(0o700)
    with subprocess.Popen(
        command("retry", checker, SESSION),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        try:
            end = time.monotonic() + 3
            while (
                not marker.exists() and proc.poll() is None and time.monotonic() < end
            ):
                time.sleep(0.01)
            require(
                marker.exists()
                and not list(root.glob("retry.*"))
                and len(list(root.glob(".kubio-migrate-*"))) == 1,
                "staging",
            )
            proc.terminate()
            out, err = proc.communicate(timeout=4)
            scan(out + err)
            require(proc.returncode == 1, "interrupt")
        finally:
            if proc.poll() is None:
                proc.kill()
    require(
        not list(root.glob("retry.*")) and not list(root.glob(".kubio-migrate-*")),
        "cleanup",
    )
    convert("retry")
    record["protections"] = PROTECTIONS
    for name, body in variants(secret).items():
        src.write_text(body)
        info = convert(name, 2, options=[*SESSION, *SELECT])
        require(src.read_text() == body and info["validation"] == "not_run", "mutation")
        record["guards"][name] = [
            {
                "code": r["code"],
                "line": r["location"]["line"],
                "column": r["location"]["column"],
            }
            for r in info["items"]
            if r["decision"] in ("invalid", "unsupported")
            and r["remedy"]
            and r["verify"]
            and "A03" in r["feature_ids"]
        ]
    scan(json.dumps(record).encode())
    return record


def audit(record):
    require(record["version"] == "kubio-migrate M28 (kubio.migrate.v1)", "version")
    require(
        record["default"] == ["session_input"] and record["old"] == "check_rejected",
        "denials",
    )
    require(record["compare"] == {"auth": "blocked", "probe": [[6, 7]]}, "preview")
    require(
        record["active"] == record["repeat"] == record["retry"]
        and record["protections"] == PROTECTIONS,
        "publication",
    )
    require(record["unsafe_publications"] == record["secret_hits"] == 0, "safety")
    report = record["profile"]
    require(
        report["method"] == "GET"
        and report["auth_input"] == "session"
        and report["copy_headers"] == PAIRS
        and report["strip_after_approval"] == ["Authorization", "Cookie"]
        and report["limits"],
        "profile",
    )
    require(set(record["guards"]) == set(DENY), "case IDs")
    for name, rows in record["guards"].items():
        require(
            any(
                r["code"] == DENY[name][2] and r["line"] > 0 and r["column"] > 0
                for r in rows
            ),
            name,
        )
    return {
        "blocked_with_both_flags": len(DENY),
        "old": record["old"],
        "default": record["default"],
        "protections": PROTECTIONS,
        "secret_hits": 0,
        "unsafe_publications": 0,
        "compare": record["compare"],
    }


def main():
    p = argparse.ArgumentParser()
    for key in ("cli", "kubio", "old", "output", "audit"):
        p.add_argument("--" + key, type=Path)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    if a.audit:
        row = load(a.audit)
        seal = a.audit.with_suffix(".plan.json")
        plan = load(seal)
        require(
            row["plan_sha256"] == sha(seal)
            and plan["source"] == sha(Path(__file__))
            and plan["template"] == sha(TEMPLATE)
            and plan["cases"] == {k: v[2] for k, v in DENY.items()},
            "seal",
        )
        print(json.dumps(audit(row)))
        return
    files = {"X": a.kubio.resolve(), "old": a.old.resolve(), "cli": a.cli.resolve()}
    plan = {
        "source": sha(Path(__file__)),
        "template": sha(TEMPLATE),
        "executable": {k: str(v) for k, v in files.items()},
        "sha256": {k: sha(v) for k, v in files.items()},
        "cases": {k: v[2] for k, v in DENY.items()},
        "expect": "block without explicit session selection and unsafe edits even with both flags; preserve original, 0600, reject old, interrupt and retry; M26 compare still differs at 6 and 7",
        "estimate_s": 6,
        "cap_s": 30,
    }
    dest = a.output
    seal = dest.with_suffix(".plan.json")
    require(not dest.exists(), "existing output")
    if a.dry_run:
        with seal.open("x") as f:
            json.dump(plan, f, indent=2)
        return
    require(load(seal) == plan, "dry run")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
        record = exercise(Path(tmp), files)
    audit(record)
    record["plan_sha256"] = sha(seal)
    with dest.open("x") as f:
        json.dump(record, f, indent=2)


if __name__ == "__main__":
    try:
        main()
    except Exception as err:  # noqa: BLE001 - suppress diagnostic inputs
        trace = err.__traceback__
        while trace and trace.tb_next:
            trace = trace.tb_next
        sys.exit(
            f"guard failure {type(err).__name__} at {trace.tb_lineno if trace else 0}"
        )
