"""Exercise the packaged CLI against private, disposable files. Never start a server."""

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "scripts/migrate"
PRIOR = ROOT / "bench/results/m22_5/checks-summary.json"
CAP = 30
GOOD = 'http://example.test:18080 {\n    bind 127.0.0.1\n    respond "ok" 200\n}\n'
ADDED = GOOD.replace("    respond", "    private_module @SECRET@\n    respond")
COLLISIONS = [
    "existing-output",
    "existing-report",
    "source-output",
    "output-report",
    "link-input",
    "link-output",
    "link-parent",
    "bad-parent",
    "missing-checker",
]


def site(body):
    return GOOD.replace('respond "ok" 200', body)


def cases():
    # Random substitutions are made in the private sandbox, never in saved results.
    return {
        "added-directive": ADDED,
        "another-site": ADDED + GOOD.replace("example.test", "other.test"),
        "import": site("import @SECRET@"),
        "snippet": "(shared) {\n    respond @SECRET@\n}\n" + site("import shared"),
        "environment": site('respond "{$M23_VALUE}" 200'),
        "placeholder": site('respond "{http.request.header.Authorization}" 200'),
        "regex": site("@r path_regexp ^/v[0-9]+\n    respond @r ok 200"),
        "cel": site('@r expression `method("GET")`\n    respond @r ok 200'),
        "dynamic-origin": site(
            "reverse_proxy {\n        dynamic a backend.test 8080\n    }"
        ),
        "tls-trust": site(
            "reverse_proxy https://localhost:8443 {\n"
            "        transport http {\n            tls_insecure_skip_verify\n        }\n    }"
        ),
        "child-option": site(
            "reverse_proxy 127.0.0.1:9010 {\n        plugin_token @SECRET@\n    }"
        ),
        "ambiguous-prefix": site("handle_path /api* {\n        respond ok 200\n    }"),
        "conflicting-handles": site(
            "handle /a {\n        respond one\n    }\n"
            "    handle /a {\n        respond two\n    }"
        ),
        "bcrypt": site(
            "basic_auth bcrypt {\n        alice @BCRYPT@\n    }\n    respond ok 200"
        ),
        "multi-user": site(
            "basic_auth argon2id kubio {\n        alice @PHC@\n"
            "        bob @PHC@\n    }\n    respond ok 200"
        ),
        "health-timeout": site(
            "reverse_proxy 127.0.0.1:9050 {\n        health_uri /status\n"
            "        health_timeout 500ms\n    }"
        ),
        "origin-credentials": site(
            "reverse_proxy 127.0.0.1:9012 {\n"
            "        header_up Authorization @SECRET@\n    }"
        ),
        "unbalanced": GOOD.rstrip()[:-1],
        "bad-quote": site('respond "@SECRET@'),
        "bad-encoding": GOOD.encode() + b"\xff",
        "incompatible-ports": GOOD
        + GOOD.replace("example.test:18080", "other.test:18081"),
        "unknown-global": "{\n    private_setting @SECRET@\n}\n" + GOOD,
    }


class Failure(ValueError):
    """Only public, fixed labels are used as errors."""


def require(ok, label):
    if not ok:
        raise Failure(label)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, value):
    with path.open("x") as f:
        json.dump(value, f, indent=2, allow_nan=False)
        f.write("\n")


def read(path):
    return json.loads(path.read_bytes())


def plan(cli_sha, kubio_sha):
    require(kubio_sha == read(PRIOR)["binaries"]["X"], "expected M22.5 general release")
    inputs = [
        Path(__file__).resolve(),
        PRIOR,
        ROOT / "scripts/kubio-migrate",
        *sorted(APP.glob("*.py")),
        APP / "rules.json",
        APP / "schema.json",
    ]
    return {
        "schema": "m23-negative-1",
        "cap_s": CAP,
        "estimate_s": {"setup": 1, "warmup": 0, "checks": 22, "cleanup": 2},
        "sha256": {"cli": cli_sha, "X": kubio_sha},
        "source_sha256": {str(p.relative_to(ROOT)): digest(p) for p in inputs},
        "blocked": list(cases()),
        "io_failures": COLLISIONS,
        "positive_runs": 2,
    }


def snapshot(folder):
    result = {}
    for p in folder.iterdir():
        info = p.lstat()
        value = os.readlink(p) if p.is_symlink() else digest(p)
        result[p.name] = (info.st_ino, info.st_mode, info.st_mtime_ns, value)
    return result


def fixture(template):
    def b64(n):
        return base64.b64encode(secrets.token_bytes(n)).decode().rstrip("=")

    marker = secrets.token_hex(20)
    salt, value = b64(16), b64(32)
    bcrypt = "$2b$12$" + secrets.token_hex(27)[:53]
    phc = f"$argon2id$v=19$m=8192,t=1,p=1${salt}${value}"
    if isinstance(template, str):
        template = (
            template.replace("@SECRET@", marker)
            .replace("@PHC@", phc)
            .replace("@BCRYPT@", bcrypt)
        ).encode()
    return template, [marker, salt, value, bcrypt, "$argon2id$", "$2b$12$"]


def command(folder, argv, code, private, deadline):
    remaining = deadline - time.monotonic()
    require(remaining > 0, "stage budget")
    p = subprocess.run(
        argv,
        check=False,
        cwd=folder,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=min(10, remaining),
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(folder),
            "TMPDIR": str(folder),
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "M23_VALUE": private[0],
        },
    )
    require(p.returncode == code, f"exit {p.returncode}, expected {code}")
    require(
        not any(b.encode() in p.stdout + p.stderr for b in private), "credential echo"
    )
    if code in (0, 2):
        require(not p.stderr, "unexpected diagnostic stream")
    return p.stdout


def diagnostic(report, name):
    require(report["schema"] == "kubio.migrate.v1", "unexpected report schema")
    require(report["status"] in ("invalid", "unsupported"), "expected block")
    require(report["validation"] == "not_run", "checker invoked for blocked input")
    blocked = [
        i for i in report["items"] if i["decision"] in ("invalid", "unsupported")
    ]
    require(blocked, "missing block reason")
    for item in blocked:
        require(
            item["reason"] and item["remedy"] and item["verify"], "missing guidance"
        )
    if name in ("added-directive", "another-site"):
        blocked = [i for i in blocked if i["location"]["line"] == 3]
        require(blocked and not blocked[0]["feature_ids"], "unclassified directive")
        require(blocked[0]["location"]["column"] == 5, "wrong column")
    if name == "another-site":
        require(
            any(
                "other.test" in i["site"] and i["decision"] == "automatic"
                for i in report["items"]
            ),
            "other site not analyzed",
        )
    first = blocked[0]
    return {
        "exit": 2,
        "status": report["status"],
        "code": first["code"],
        "feature_ids": first["feature_ids"],
        "line": first["location"]["line"],
        "column": first["location"]["column"],
    }


def trial(folder, name, template, args, deadline):
    source = folder / "Caddyfile"
    out = folder / "kubio.toml"
    report = folder / "migration.json"
    checker = args.kubio
    data, private = fixture(template)
    source.write_bytes(data)
    source.chmod(0o600)
    if name == "existing-output":
        out.write_text(private[0])
    elif name == "existing-report":
        report.write_text(private[0])
    elif name == "source-output":
        out = source
    elif name == "output-report":
        report = out
    elif name in ("link-input", "link-output", "link-parent"):
        link = folder / "link"
        link.symlink_to(folder if name == "link-parent" else source)
        if name == "link-input":
            source = link
        else:
            out = link / "output" if name == "link-parent" else link
    elif name == "bad-parent":
        out = source / "output"
    elif name == "missing-checker":
        checker = folder / "missing"

    before = snapshot(folder)
    cmd = [
        args.cli,
        "convert",
        source,
        "--format",
        "json",
        "--out",
        out,
        "--report",
        report,
        "--kubio",
        checker,
    ]
    if name in COLLISIONS:
        command(folder, cmd, 1, private, deadline)
        require(
            snapshot(folder) == before,
            "existing file changed or staging file left behind",
        )
        return 1

    success = name == "positive"
    code = 0 if success else 2
    inspect = [args.cli, "inspect", source]
    human = command(folder, inspect, code, private, deadline)
    require(human and snapshot(folder) == before, "human inspection modified input")
    machine = command(folder, [*inspect, "--format", "json"], code, private, deadline)
    require(snapshot(folder) == before, "JSON inspection modified input")
    converted = command(folder, cmd, code, private, deadline)
    require(report.read_bytes() == converted, "report bytes disagree with stdout")
    require(stat.S_IMODE(report.stat().st_mode) == 0o600, "report permissions")
    produced = json.loads(converted)
    inspected = json.loads(machine)
    require(inspected["validation"] == "not_run", "inspection validated")
    require(dict(produced, validation="not_run") == inspected, "inconsistent trace")
    after = snapshot(folder)
    after.pop(report.name)
    if not success:
        require(after == before, "blocked output published or inputs modified")
        return diagnostic(produced, name)

    require(
        produced["status"] == "ready" and produced["validation"] == "passed", "positive"
    )
    require(stat.S_IMODE(out.stat().st_mode) == 0o600, "TOML permissions")
    ready = snapshot(folder)
    checked = command(folder, [checker, "check", "-c", out], 0, private, deadline)
    require(checked == os.fsencode(out) + b" OK\n", "independent check")
    require(snapshot(folder) == ready, "checker changed output")
    after.pop(out.name)
    require(after == before, "unexpected write")
    return {
        "toml": digest(out),
        "report": digest(report),
        "inspect": hashlib.sha256(machine).hexdigest(),
    }


def run(args, deadline):
    results = {"positive": [], "blocked": {}, "io_failures": {}}
    trials = (
        [("positive", GOOD)] * 2
        + list(cases().items())
        + [(name, GOOD) for name in COLLISIONS]
    )
    for name, template in trials:
        try:
            with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as folder:
                value = trial(Path(folder), name, template, args, deadline)
        except Failure as error:
            raise RuntimeError(f"{name} failed ({error})") from None
        except (
            OSError,
            subprocess.SubprocessError,
            LookupError,
            TypeError,
            ValueError,
        ) as error:
            # Error messages may contain the input. Only name and exception class are public.
            raise RuntimeError(f"{name} failed ({type(error).__name__})") from None
        if name == "positive":
            results[name].append(value)
        else:
            results["io_failures" if name in COLLISIONS else "blocked"][name] = value
    return results


def audit(record, seal):
    spec = seal["plan"]
    require(
        record["plan"] == spec == plan(spec["sha256"]["cli"], spec["sha256"]["X"]),
        "plan",
    )
    require(0 < seal["dry_s"] < record["elapsed_s"] <= CAP, "time")
    require(sum(spec["estimate_s"].values()) <= CAP, "estimate")
    pairs = record["positive"]
    require(len(pairs) == 2 and pairs[0] == pairs[1], "non-deterministic output")
    require(set(pairs[0]) == {"toml", "report", "inspect"}, "missing checksums")
    for sha in [*spec["sha256"].values(), *pairs[0].values()]:
        require(re.fullmatch(r"[a-f0-9]{64}", sha), "invalid digest")
    require(
        record["io_failures"] == dict.fromkeys(COLLISIONS, 1), "collision not rejected"
    )
    require(list(record["blocked"]) == spec["blocked"], "incomplete blocks")
    known = read(APP / "rules.json")["rules"]
    for key, row in record["blocked"].items():
        require(
            row["exit"] == 2 and row["status"] in ("unsupported", "invalid"),
            "invalid block",
        )
        require(re.fullmatch("[a-zA-Z0-9_.-]{1,80}", row["code"]), "invalid code")
        require(row["line"] >= 1 and row["column"] >= 1, "invalid location")
        require(set(row["feature_ids"]) <= known.keys(), "unknown feature")
        if key in ("added-directive", "another-site"):
            require(
                (row["line"], row["column"], row["feature_ids"]) == (3, 5, []),
                "plugin location",
            )
    return {
        "blocked": len(spec["blocked"]),
        "io_failures": len(COLLISIONS),
        "positive_runs": len(pairs),
        "elapsed_s": record["elapsed_s"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path)
    parser.add_argument("--kubio", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--audit", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.audit:
        print(
            json.dumps(
                audit(read(args.audit), read(args.audit.with_suffix(".plan.json")))
            )
        )
        return
    if not all((args.cli, args.kubio, args.output)):
        parser.error("--cli, --kubio, --output required")
    start = time.monotonic()
    args.cli, args.kubio = (
        args.cli.resolve(strict=True),
        args.kubio.resolve(strict=True),
    )
    spec = plan(digest(args.cli), digest(args.kubio))
    seal_path = args.output.with_suffix(".plan.json")
    require(not args.output.exists(), "output exists")
    if args.dry_run:
        save(seal_path, {"plan": spec, "dry_s": time.monotonic() - start})
        print(json.dumps(spec, indent=2))
        return
    seal = read(seal_path)
    require(seal["plan"] == spec, "dry-run inputs differ")
    record = run(args, start + CAP - seal["dry_s"] - 1)
    record.update(plan=spec, elapsed_s=seal["dry_s"] + time.monotonic() - start)
    summary = audit(record, seal)
    save(args.output, record)
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
