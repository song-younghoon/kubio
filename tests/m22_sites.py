"""Offline-auditable Caddy/B/X site contracts. HTTP only, synthetic local traffic."""

import argparse
import base64
import contextlib
import gzip
import hashlib
import html
import http.client
import http.server
import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from m22_sites_cases import ASSETS, CASES, HERE, request_for

LOCAL = "127.0.0.1"
ARMS = "CBX"
OMITTED = (
    "descendants_only",
    "path_ascii_case_insensitive",
    "errors",
    "redirect_status",
    "preserve_query",
    "preserve_host",
    "rewrite_query",
    "append_response_headers",
)

# All raw headers, including ones outside the service contract, are retained.
# These normalizations are part of the dry-run plan, not learned from observations.
DIFFERENCES = {
    "Date, Last-Modified": "Runtime timestamps. Check actual conditional GET.",
    "ETag": "Opaque per provider. Use exact tag from that provider for validation.",
    "Server, Via, X-Request-Id": "Server identity and dynamic correlation fields.",
    "Content-Encoding": "Compare negotiated encoding and Vary, decode before hashing.",
    "Content-Length, Transfer-Encoding": "Representation framing differs. Check bytes and HEAD length.",
    "Location": "Compare literal URI without following it. No port normalization.",
    "308 canonical GET body": "Check Caddy's Go-generated HTML link and Kubio's empty body separately.",
    "Origin Host": "Explicit upstream authority or public request authority, including port.",
    "Pool order": "Allowed set and counts, no comparison of selection order.",
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest(path):
    return sha(path.read_bytes())


def render(arm, port, origins):
    name = "Caddyfile.in" if arm == "C" else "kubio.toml.in"
    source = (HERE / name).read_text()
    if arm == "B":
        # Project the X configuration to old syntax, without turning off origin safety.
        source = "".join(
            line
            for line in source.splitlines(keepends=True)
            if not line.startswith(tuple(key + " =" for key in OMITTED))
        ).replace(", canonical_uris = true", "")
        # Exact /api must precede the inclusive prefix on M21.
        prefix = source.index('[[site.route]]\npath_prefix = "/api"')
        bare = source.index('[[site.route]]\npath = "/api"')
        end = source.index("[[site.route]]", bare + 1)
        source = source[:prefix] + source[bare:end] + source[prefix:bare] + source[end:]
    for key, value in {"PORT": port, **origins}.items():
        source = source.replace(f"@{key}@", str(value))
    return source


def fields(headers, name):
    return [value for key, value in headers if key.lower() == name.lower()]


def later(condition, description):
    deadline = time.monotonic() + 1
    while not condition():
        if time.monotonic() >= deadline:
            raise TimeoutError(description)
        time.sleep(0.005)


class Origin(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        owner = self.server
        probe = self.path == "/health"
        if probe:
            code, response = (200 if owner.ready else 503), b"probe"
        elif self.path == "/missing":
            code, response = 404, b"api missing"
        else:
            code, response = 200, f"served by {owner.label}".encode()
        owner.log.append(
            {
                "origin": owner.label,
                "method": self.command,
                "target": self.path,
                "headers": list(self.headers.raw_items()),
                "body": self.rfile.read(
                    int(self.headers.get("Content-Length", "0"))
                ).decode(),
                "status": code,
                "time_ns": time.monotonic_ns(),
            }
        )
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(response)))
        self.send_header("X-Internal", "backend")
        self.send_header("Set-Cookie", "first=one; Path=/")
        self.send_header("Set-Cookie", "second=two; Path=/")
        self.end_headers()
        self.wfile.write(response)

    do_POST = do_GET


@contextlib.contextmanager
def origin(label, log):
    with http.server.ThreadingHTTPServer((LOCAL, 0), Origin) as server:
        server.label = label
        server.log = log
        server.ready = True
        worker = threading.Thread(
            target=server.serve_forever, args=(0.01,), daemon=True
        )
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join(timeout=0.5)


@contextlib.contextmanager
def start(binary, arm, config, folder, port, meta):
    env = dict(
        os.environ,
        HOME=str(folder),
        XDG_CONFIG_HOME=str(folder / "config"),
        XDG_DATA_HOME=str(folder / "data"),
    )
    path = "Caddyfile" if arm == "C" else "kubio.toml"
    (folder / path).write_text(config)
    if arm == "C":
        validate = ["adapt", "--validate", "--config", path]
        launch = ["run", "--config", path]
    else:
        validate = ["check", "-c", path]
        launch = ["run", "-c", path]
    result = subprocess.run(
        [binary, *validate],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        cwd=folder,
        timeout=1,
    )
    meta["validation"] = {
        "args": validate,
        "stdout": json.loads(result.stdout)
        if arm == "C" and result.returncode == 0
        else result.stdout,
        "stderr": result.stderr,
        "exit": result.returncode,
    }
    result.check_returncode()
    meta["launch"] = launch
    log = folder / "process.log"
    with log.open("wb") as logs:
        proc = subprocess.Popen(
            [binary, *launch], cwd=folder, env=env, stdout=logs, stderr=logs
        )
        try:

            def up():
                if proc.poll() is not None:
                    raise RuntimeError(log.read_text())
                with socket.socket() as client:
                    client.settimeout(0.2)
                    return client.connect_ex((LOCAL, port)) == 0

            later(up, f"{arm} startup")
            yield
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=0.6)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=0.2)
            meta["exit"] = proc.returncode
            meta["log"] = log.read_text()


def exchange(port, request, ledger):
    with contextlib.closing(
        http.client.HTTPConnection(LOCAL, port, timeout=1)
    ) as client:
        start_ns = time.monotonic_ns()
        client.request(
            request["method"],
            request["target"],
            request["body"].encode(),
            headers=request["headers"],
        )
        response = client.getresponse()
        body = response.read(65536)
        return {
            "start_ns": start_ns,
            "end_ns": time.monotonic_ns(),
            "request": request,
            "status": response.status,
            "headers": response.getheaders(),
            "wire_body": base64.b64encode(body).decode(),
            "origin_start": ledger,
        }


def exercise(binary, arm, port, home, servers, log, raw):
    ports = {k: v.server_port for k, v in servers.items()}
    config = render(arm, port, ports)
    folder = home / arm
    folder.mkdir()
    shutil.copytree(HERE / "public", folder / "public")
    meta = {"port": port, "config": config, "requests": {}, "health": {}}
    raw["runs"][arm] = meta
    validators = {}
    with start(binary, arm, config, folder, port, meta):
        for case, spec in CASES.items():
            if case.startswith("pool."):
                ready = case != "pool.exclude"
                servers["A"].ready = ready
                mark = len(log)
                meta["health"][case] = mark
                # Allow the first probe to race with the toggle. Observe two
                # responses under the new policy before testing routed traffic.
                later(
                    lambda ready=ready, mark=mark: (
                        sum(
                            e["origin"] == "A"
                            and e["target"] == "/health"
                            and e["status"] == (200 if ready else 503)
                            for e in log[mark:]
                        )
                        >= 2
                    ),
                    f"{arm} {case}",
                )
            request = request_for(spec, validators)
            rows = meta["requests"][case] = []
            for _ in range(spec["count"]):
                row = exchange(port, request, len(log))
                row["origin_end"] = len(log)
                rows.append(row)
                if case == "spa.get":
                    validators = {k.lower(): v for k, v in row["headers"]}


def decoded(row):
    data = base64.b64decode(row["wire_body"], validate=True)
    encoding = fields(row["headers"], "content-encoding")
    if encoding == ["gzip"]:
        return gzip.decompress(data)
    if encoding == ["zstd"]:
        try:
            from compression import zstd
        except ImportError:
            return subprocess.check_output(["zstd", "-qdc"], input=data, timeout=1)
        return zstd.decompress(data)
    return data


def check_response(arm, case, spec, row, calls, ports):
    """Check independent site expectations, including unexpected origin side-effects."""
    failures = []

    def expect(key, actual, wanted):
        if actual != wanted:
            failures.append({"field": key, "got": actual, "expected": wanted})

    headers = row["headers"]
    expect("status", row["status"], spec["status"])
    location = spec.get("location")
    expect("location", fields(headers, "location"), [location] if location else [])
    expected_body = spec["body"]
    if arm == "C" and spec.get("canonical"):
        expected_body = f'<a href="{html.escape(location)}">Permanent Redirect</a>.\n\n'
    expect(
        "encoding",
        fields(headers, "content-encoding"),
        [spec["coding"]] if spec.get("coding") else [],
    )
    if spec.get("vary"):
        vary = {
            token.strip().lower()
            for h in fields(headers, "vary")
            for token in h.split(",")
        }
        expect("vary", sorted(vary), ["accept-encoding"])
    if case in {"spa.get", "spa.head", "spa.range"}:
        expect("length", fields(headers, "content-length"), [str(spec["length"])])
        expect("accept-ranges", fields(headers, "accept-ranges"), ["bytes"])
        expect(
            "type",
            [v.split(";")[0] for v in fields(headers, "content-type")],
            ["text/plain"],
        )
    if case == "spa.range":
        expect(
            "range",
            fields(headers, "content-range"),
            [f"bytes 2-6/{len(ASSETS['main'])}"],
        )
    if case == "spa.get":
        for key in ("etag", "last-modified"):
            expect(key, len(fields(headers, key)), 1)
    wanted = spec.get("origins", [])
    expect("origin.count", len(calls), int(bool(wanted)))
    cookies = ["first=one; Path=/", "second=two; Path=/"] if wanted else []
    if case == "rules.cookies":
        cookies = ["a=one; Path=/", "b=two; Path=/"]
    expect("cookies", fields(headers, "set-cookie"), cookies)
    expect(
        "x-site", fields(headers, "x-site"), ["public"] if case == "rules.match" else []
    )
    expect(
        "x-internal",
        fields(headers, "x-internal"),
        ["backend"] if wanted and case != "rules.match" else [],
    )
    if wanted and calls:
        call = calls[0]
        label = call["origin"]
        expect("origin.allowed", label in wanted, True)
        expect("origin.status", call["status"], spec["status"])
        request = row["request"]
        for key in ("method", "body"):
            expect(f"origin.{key}", call[key], request[key])
        expect("origin.target", call["target"], spec.get("upstream", request["target"]))
        if expected_body == "from origin":
            expected_body = f"served by {label}"
        forwarded = request["headers"]["Host"]
        edit = case == "rules.match"
        for field, required in {
            "host": [forwarded if edit else f"{LOCAL}:{ports[label]}"],
            "x-forwarded-for": [LOCAL],
            "x-forwarded-host": [forwarded],
            "x-forwarded-proto": ["http"],
            "x-mode": [request["headers"]["X-Mode"]]
            if "X-Mode" in request["headers"]
            else [],
            "x-route": ["primary"] if edit else [],
            "x-discard": [request["headers"]["X-Discard"]]
            if "X-Discard" in request["headers"] and not edit
            else [],
        }.items():
            expect(f"origin.{field}", fields(call["headers"], field), required)
    expect("decoded_body.sha256", sha(decoded(row)), sha(expected_body.encode()))
    return failures


def audit(raw):
    if (
        raw["expected"] != CASES
        or raw["arms"] not in (ARMS, "CB")
        or set(raw["runs"]) != set(raw["arms"])
        or raw["policy"] != DIFFERENCES
    ):
        raise ValueError("missing arm or different normalization policy")
    ports = raw["origins"]
    if (
        len({m["port"] for m in raw["runs"].values()} | set(ports.values()))
        != len(raw["arms"]) + 2
    ):
        raise ValueError("overlapping ports")
    cases = {case: {"expected": spec} for case, spec in CASES.items()}
    log = raw["ledger"]
    accounted = []
    for arm in raw["arms"]:
        meta = raw["runs"][arm]
        if (
            meta["config"] != render(arm, meta["port"], ports)
            or meta["validation"]["exit"]
            or meta["exit"]
            or set(meta["requests"]) != set(CASES)
        ):
            raise ValueError(
                f"{arm} configuration, startup, shutdown or case coverage mismatch"
            )
        validators = {}
        for case, spec in CASES.items():
            rows = meta["requests"][case]
            if len(rows) != spec["count"]:
                raise ValueError(f"missing rows {case}")
            failures, origins = [], []
            if case.startswith("pool."):
                status = 503 if case == "pool.exclude" else 200
                start = meta["health"][case]
                probes = log[start : rows[0]["origin_start"]]
                if (
                    sum(
                        e["origin"] == "A"
                        and e["target"] == "/health"
                        and e["status"] == status
                        for e in probes
                    )
                    < 2
                ):
                    raise ValueError(f"{arm} {case} incomplete probes")
            for row in rows:
                if row["request"] != request_for(spec, validators):
                    raise ValueError(f"{arm} {case} request mismatch")
                if case == "spa.get":
                    validators = {k.lower(): v for k, v in row["headers"]}
                calls = []
                for i in range(row["origin_start"], row["origin_end"]):
                    if log[i]["target"] == "/health":
                        continue
                    if not row["start_ns"] <= log[i]["time_ns"] <= row["end_ns"]:
                        raise ValueError("origin outside client request window")
                    calls.append(log[i])
                    accounted.append(i)
                    origins.append(log[i]["origin"])
                failures.extend(check_response(arm, case, spec, row, calls, ports))
            if sorted(set(origins)) != spec.get("origins", []):
                failures.append(
                    {
                        "field": "origin.set",
                        "got": sorted(set(origins)),
                        "expected": spec.get("origins", []),
                    }
                )
            cases[case][arm] = {
                "pass": not failures,
                "failures": failures,
                "origins": origins,
            }
    if accounted != [i for i, e in enumerate(log) if e["target"] != "/health"]:
        raise ValueError("unaccounted or duplicated origin requests")
    return cases


def summary(raw):
    if raw["cases"] != audit(raw):
        raise ValueError("stale case results")
    failed = {
        arm: [k for k, v in raw["cases"].items() if not v[arm]["pass"]]
        for arm in raw["arms"]
    }
    return {"total": len(CASES), "failed": failed, "elapsed": raw["elapsed"]}


def run(raw, binaries):
    with (
        tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as path,
        contextlib.ExitStack() as stack,
    ):
        log = raw["ledger"] = []
        servers = {k: stack.enter_context(origin(k, log)) for k in "AB"}
        raw["origins"] = {k: v.server_port for k, v in servers.items()}
        reserved = {}
        for arm in raw["arms"]:
            sock = stack.enter_context(socket.socket())
            sock.bind((LOCAL, 0))
            reserved[arm] = sock
        for arm in raw["arms"]:
            port = reserved[arm].getsockname()[1]
            reserved[arm].close()
            exercise(binaries[arm], arm, port, Path(path), servers, log, raw)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", type=Path, default=Path("dist/m21/kubio-B"))
    parser.add_argument("--kubio", type=Path, default=os.getenv("KUBIO"))
    parser.add_argument("--caddy", type=Path, default=Path("/usr/bin/caddy"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--audit", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--smoke", action="store_true", help="L1 preflight with C and B only"
    )
    args = parser.parse_args()
    if args.audit:
        raw = json.loads(args.audit.read_text())
    else:
        if not args.output or not (args.kubio or args.smoke):
            parser.error("--output and --kubio required")
        binaries = {"B": args.before.resolve(), "C": args.caddy.resolve()}
        if not args.smoke:
            binaries["X"] = args.kubio.resolve()
        manifest = json.loads(
            (HERE.parents[2] / "bench/results/m20/manifest.json").read_text()
        )
        hashes = {arm: digest(path) for arm, path in binaries.items()}
        if hashes["C"] != manifest["executables"]["C"]["sha256"]:
            parser.error("Caddy binary differs from the M20 reference")
        plan = {
            "arms": "CB" if args.smoke else ARMS,
            "sha256": hashes,
            "policy": DIFFERENCES,
            "cases": list(CASES),
            "cap_s": 6,
            "estimate_s": {
                "startup_checks": 1,
                "warmup": 0,
                "interaction": 2,
                "cleanup": 1,
            },
            "expected": CASES,
            "source_sha256": {
                str(p.resolve().relative_to(HERE.parents[2])): digest(p)
                for p in [
                    Path(__file__),
                    Path(__file__).with_name("m22_sites_cases.py"),
                    *HERE.rglob("*"),
                ]
                if p.is_file()
            },
        }
        plan_file = args.output.with_suffix(".plan.json")
        if args.output.exists():
            parser.error("use a fresh output path")
        if args.dry_run:
            with plan_file.open("x") as file:
                json.dump(plan, file, indent=2)
            print(json.dumps(plan, indent=2))
            return
        if plan != json.loads(plan_file.read_text()):
            parser.error("dry-run inputs changed")
        raw = {**plan, "runs": {}}

        def expired(*_):
            raise TimeoutError("sites budget")

        signal.signal(signal.SIGALRM, expired)
        signal.alarm(4)
        start = time.monotonic()
        try:
            run(raw, binaries)
            raw["cases"] = audit(raw)
        finally:
            signal.alarm(0)
            raw["elapsed"] = time.monotonic() - start
            with args.output.open("x") as file:
                json.dump(raw, file, indent=2)
    report = summary(raw)
    print(json.dumps(report, indent=2))
    if report["failed"]["C"] or report["failed"].get("X"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
