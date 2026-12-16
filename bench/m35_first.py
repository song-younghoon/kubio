"""M35 README walkthrough in a fresh K archive, then short loopback regressions."""

import argparse
import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

CAP = 17
ROOT = Path(__file__).resolve().parents[1]
SUITES = {
    "proxy": ["M3 exact B", "POST count 1", "WebSocket OK", "slow download"],
    "reload": ["failures=0 poison=0", "old response completed"],
    "http3": ["verified ALPN h3", "UDP off"],
    "tls": ["verified local CA", "+ H2 reload"],
    "files": ["validators, range, gzip, zstd, isolation OK"],
    "proxy_grpc": ["gRPC streams", "unknown CA and mismatched SAN rejected"],
}
CORE = ["M1 OK", "M2 OK", "Limits and control OK", "1 passed; 0 failed"]
CASES = {
    "smoke": CORE,
    "lean-integration": CORE,
    **SUITES,
}
INPUTS = [
    "scripts/env.sh",
    "scripts/smoke.sh",
    "examples/hello.toml",
    "examples/public/index.html",
    "examples/local.toml",
    "tests/core.py",
    "tests/integration.rs",
    *[f"tests/{name}.py" for name in SUITES],
]
TLS_SNIPPET = r"## 로컬 시작.*?```toml\n(.*?)```"


def sha(file):
    with file.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def tls_example(root):
    text = (root / "docs/tls.md").read_text()
    return re.search(TLS_SNIPPET, text, re.DOTALL)[1].encode()


def dump(path, value):
    with path.open("x") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        print(file=f)


def preflight(work):
    source = work / "K"
    assert not (source / "dist").exists()
    hashes = {f: sha(source / f) for f in INPUTS}
    assert hashes == {f: sha(ROOT / f) for f in INPUTS}
    assert tls_example(source) == tls_example(ROOT)
    hashes["local.toml"] = hashlib.sha256(tls_example(source)).hexdigest()
    bins = {}
    for arm, target in [("K", source / "target"), ("lean", work / "lean")]:
        assert (target / "debug/kubio").is_file()
        assert any(
            f.is_file() and not f.suffix
            for f in (target / "debug").rglob("integration-*")
        )
        bins[arm] = sha(target / "release/kubio")
    return {
        "schema": 1,
        "release_sha256": bins,
        "inputs": hashes,
        "cap_s": CAP,
        "budget_s": {
            "checks": 1,
            "integration": 3,
            "first": 2,
            "parallel_suites": 10,
            "cleanup": 1,
        },
        "expect": CASES,
        "order": [
            "scripts/smoke.sh",
            "K hello",
            "lean hello",
            "local TLS",
            "lean-integration",
            "parallel regression",
        ],
    }


def free(port):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))


def run_suite(name, source, env, deadline):
    args = [sys.executable, "-B", "tests/" + name + ".py"]
    if name == "smoke":
        args = ["./scripts/smoke.sh"]
    elif name == "lean-integration":
        args = [
            "cargo",
            "test",
            "--locked",
            "--offline",
            "--no-default-features",
            "--test",
            "integration",
            "--target-dir",
            str(source.parent / "lean"),
            "--",
            "--nocapture",
        ]
    elif name == "tls":
        args += ["--h2"]
    start = time.monotonic()
    with subprocess.Popen(
        args,
        cwd=source,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        env=env,
    ) as p:
        try:
            out, err = p.communicate(timeout=deadline - start)
        except BaseException:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
            raise
    # Keep only whitelisted markers. Test diagnostics may contain synthetic secrets.
    return {
        "elapsed_ms": round((time.monotonic() - start) * 1000),
        "exit": p.returncode,
        "compiled": b"Compiling " in err,
        "markers": [m for m in CASES[name] if m.encode() in out],
        "stdout_sha256": hashlib.sha256(out).hexdigest(),
    }


def walkthrough(exe, folder, env, deadline, https=False):
    if https:
        cfg = Path("local.toml")
        (folder / cfg).write_bytes(tls_example(ROOT))
        free(8080)
        free(8443)
    else:
        cfg = Path("examples/hello.toml")
        free(18080)
    sock = folder / cfg.parent / ".kubio" / (cfg.name + ".sock")
    assert not sock.exists()

    def call(*command):
        return subprocess.check_output(
            command,
            cwd=folder,
            env=env,
            stderr=subprocess.PIPE,
            timeout=deadline - time.monotonic(),
        )

    def cli(command):
        return call(exe, command, "-c", cfg)

    version = call(exe, "--version").strip().decode()
    assert cli("check").strip() == f"{(folder / cfg).resolve()} OK".encode()
    curl = ["curl", "-q", "--noproxy", "*", "-fsS"]
    with subprocess.Popen(
        [exe, "run", "-c", cfg], cwd=folder, env=env, stderr=subprocess.DEVNULL
    ) as p:
        try:
            while not sock.exists() or (
                https and not (folder / ".kubio/tls/root.pem").is_file()
            ):
                if p.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("startup failed")
                time.sleep(0.005)
            if https:
                redir = call(*curl, "-i", "http://localhost:8080/")
                assert (
                    redir.startswith(b"HTTP/1.1 308 ")
                    and b"https://localhost:8443/" in redir
                )
                health = call(*curl, "http://localhost:8080/health")
                body = call(
                    *curl, "--cacert", ".kubio/tls/root.pem", "https://localhost:8443/"
                )
            else:
                health = call(
                    *curl,
                    "--retry",
                    "5",
                    "--retry-connrefused",
                    "http://localhost:18080/healthz",
                )
                body = call(*curl, "http://localhost:18080/")
            status = json.loads(cli("status"))
            if not https:
                assert cli("reload").strip() == b"reloaded"
                assert b"kubio_reload_success_total 1\n" in cli("metrics")
            assert cli("stop").strip() == b"draining"
            rc = p.wait(timeout=deadline - time.monotonic())
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
    return {
        "version": version,
        "ready": status["ready"],
        "generation": status["generation"],
        "health": health.decode(),
        "body_sha256": hashlib.sha256(body).hexdigest(),
        "stopped": rc == 0 and not sock.exists(),
        "reload_and_metrics": not https,
        "verified_https": https,
    }


def audit(path):
    result = json.loads(path.read_text())
    plan = json.loads(path.with_suffix(".plan.json").read_text())
    assert result["plan_sha256"] == sha(path.with_suffix(".plan.json"))
    assert result["elapsed_s"] <= sum(plan["budget_s"].values()) == plan["cap_s"] == CAP
    assert (
        result["ok"]
        and result["suites"].keys() == CASES.keys()
        and plan["expect"] == CASES
    )
    assert plan["inputs"] == {
        **{f: sha(ROOT / f) for f in INPUTS},
        "local.toml": hashlib.sha256(tls_example(ROOT)).hexdigest(),
    }
    for name, markers in CASES.items():
        row = result["suites"][name]
        assert row["exit"] == 0 and row["markers"] == markers and not row["compiled"]
        assert 0 < row["elapsed_ms"] <= result["elapsed_s"] * 1000 + 1
    assert set(result["direct"]) == {"K", "lean", "https"}
    assert len(set(plan["release_sha256"].values())) == 2
    for key, item in result["direct"].items():
        secure = key == "https"
        expected = (
            hashlib.sha256(b"ok").hexdigest()
            if secure
            else plan["inputs"]["examples/public/index.html"]
        )
        assert item["version"].startswith("kubio ") and item["health"] == "ok"
        assert (
            item["ready"] == item["generation"] == 1 and item["body_sha256"] == expected
        )
        assert (
            item["stopped"]
            and item["verified_https"] == secure
            and item["reload_and_metrics"] != secure
        )
    return {
        "walkthroughs": 3,
        "regression_suites": len(CASES),
        "elapsed_s": result["elapsed_s"],
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    modes = p.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true")
    modes.add_argument("--audit", action="store_true")
    args = p.parse_args()
    if not __debug__:
        p.error("assertions required")
    out = args.output
    if args.audit:
        print(json.dumps(audit(out)))
        return
    # The exact README and TLS ports may belong to unrelated local services.
    if not os.environ.get("M35_FIRST_NS"):
        os.environ["M35_FIRST_NS"] = "1"
        os.execvp(
            "bwrap",
            [
                "bwrap",
                "--unshare-net",
                "--bind",
                "/",
                "/",
                "--dev-bind",
                "/dev",
                "/dev",
                "--proc",
                "/proc",
                "--",
                sys.executable,
                "-B",
                *sys.argv,
            ],
        )
    work = Path(os.environ["KUBIO_WORK"]).resolve(strict=True)
    source = work / "K"
    manifest = out.with_suffix(".plan.json")
    if args.dry_run:
        dump(manifest, preflight(work))
        print(manifest, CAP, "seconds")
        return
    if out.exists() or not manifest.is_file():
        p.error("use a fresh output after --dry-run")
    start = time.monotonic()
    deadline = start + CAP - 0.7
    record = {"plan_sha256": sha(manifest), "ok": False, "direct": {}, "suites": {}}
    try:
        assert preflight(work) == json.loads(manifest.read_text())
        env = dict(
            os.environ,
            KUBIO_WORK=str(source),
            KUBIO=str(source / "target/release/kubio"),
            KUBIO_LEAN=str(work / "lean/release/kubio"),
            CARGO_NET_OFFLINE="true",
            PYTHONDONTWRITEBYTECODE="1",
        )
        for var in ("PYTHONOPTIMIZE", "SSLKEYLOGFILE", "PYTHONPATH"):
            env.pop(var, None)
        with TemporaryDirectory(dir=work) as tmp:
            env["TMPDIR"] = tmp
            for name in ["smoke", "K", "lean", "https", "lean-integration"]:
                if name in CASES:
                    record["suites"][name] = run_suite(name, source, env, deadline)
                else:
                    exe = env["KUBIO_LEAN" if name == "lean" else "KUBIO"]
                    record["direct"][name] = walkthrough(
                        exe,
                        Path(tmp) if name == "https" else source,
                        env,
                        deadline,
                        name == "https",
                    )
            with ThreadPoolExecutor(max_workers=len(SUITES)) as pool:
                tasks = {
                    name: pool.submit(run_suite, name, source, env, deadline)
                    for name in SUITES
                }
                for name, future in tasks.items():
                    record["suites"][name] = future.result()
        record["ok"] = all(
            x["exit"] == 0 and x["markers"] == CASES[k] and not x["compiled"]
            for k, x in record["suites"].items()
        )
    except Exception as e:
        record["error"] = type(e).__name__
        raise
    finally:
        record["elapsed_s"] = round(time.monotonic() - start, 3)
        dump(out, record)
    print(json.dumps(audit(out)))


if __name__ == "__main__":
    main()
