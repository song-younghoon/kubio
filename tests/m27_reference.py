"""Loopback Caddy preflight and private fixtures. Credentials live only in the temp tree or RAM."""

import argparse
import base64
import contextlib
import hashlib
import http.client
import http.server
import json
import os
import secrets
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import tls

IP, HOST = "127.0.0.1", "manual.test"
USER = "X-Authenticated-User"
CADDY = Path("/usr/bin/caddy")
PIN = "a563843e11cbce39c557bd429ebb787d56f49d51d9bbb3292cd9b36b37a60cdf"


def require(ok, name):
    if not ok:
        raise ValueError(name)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def env(root):
    return dict(
        os.environ,
        HOME=str(root),
        XDG_CONFIG_HOME=str(root / "config"),
        XDG_DATA_HOME=str(root / "data"),
        NO_PROXY="*",
        no_proxy="*",
    )


def command(root, *args, password=None, ok=True):
    # Never include command-line arguments, input or captured output in exceptions.
    result = subprocess.run(
        args,
        check=False,
        input=password,
        cwd=root,
        env=env(root),
        capture_output=True,
        timeout=9,
    )
    require((result.returncode == 0) == ok, "unexpected exit from " + str(args[1]))
    return result


def hasher(root, algorithm, password, cost=10):
    flags = ["--bcrypt-cost", str(cost)] if algorithm == "bcrypt" else []
    return (
        command(
            root,
            CADDY,
            "hash-password",
            "--algorithm",
            algorithm,
            *flags,
            password=password,
        )
        .stdout.strip()
        .decode()
    )


def token(name, pw):
    return "Basic " + base64.b64encode(name.encode() + b":" + pw).decode()


def config(ports, body):
    return f"""{{
    admin {IP}:{ports["admin"]}
    auto_https off
    grace_period 4s
    servers {{
        protocols h1 h2
    }}
}}

https://{HOST}:{ports["tls"]} {{
    bind {IP}
    tls leaf.pem leaf.key
    route {{
{body}
    }}
}}
"""


def stage(path, data):
    with path.open("x") as f:
        path.chmod(0o600)
        f.write(data)


@contextlib.contextmanager
def web(handler):
    class Server(http.server.ThreadingHTTPServer):
        def handle_error(self, *_):
            # Exceptions from test threads must not disclose request data.
            self.failed = True

    with Server((IP, 0), handler) as server:
        server.failed = False
        worker = threading.Thread(
            target=server.serve_forever, args=(0.01,), daemon=True
        )
        worker.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            worker.join(1)
            require(not server.failed, "origin error")


@contextlib.contextmanager
def process(root, args, record, secrets):
    # Drain logs in memory. Never retain access logs, credentials or untrusted lines.
    with subprocess.Popen(
        args, cwd=root, env=env(root), stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    ) as child:
        lines = []

        def drain():
            lines.extend(child.stdout)

        collector = threading.Thread(target=drain, daemon=True)
        collector.start()
        try:
            yield child
        finally:
            child.terminate()
            try:
                record["exit"] = child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                child.kill()
                record["exit"] = child.wait()
            collector.join(1)
            record["log_secret_hits"] = hits(b"".join(lines), secrets)


def hits(data, values):
    return sum((v.encode() if isinstance(v, str) else v) in data for v in values)


def request(sock, path, headers, data=b"", host=HOST, method="GET"):
    fields = [("Host", host), *headers]
    if data:
        fields.append(("Content-Length", str(len(data))))
    head = (
        f"{method} {path} HTTP/1.1\r\n"
        + "".join(f"{k}: {v}\r\n" for k, v in fields)
        + "\r\n"
    )
    sock.sendall(head.encode() + data)
    response = http.client.HTTPResponse(sock)
    response.begin()
    return response


def run(root, record):
    tls.openssl(root)
    name = secrets.token_hex(12)
    password = secrets.token_hex(36).encode()
    digest = hasher(root, "bcrypt", password)
    secrets_used = [name, password, digest]
    ports = dict(zip(["tls", "admin"], tls.ports(2), strict=True))
    receipts = record["receipts"] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            receipts.append(
                {
                    "id": self.headers[USER] == name,
                    "count": len(self.headers.get_all(USER, [])),
                    "credential": "Authorization" in self.headers,
                }
            )
            self.send_response(200)
            self.end_headers()

    with web(Handler) as origin:
        stage(
            root / "Caddyfile",
            config(
                ports,
                f"""        basic_auth {{
            {name} {digest}
        }}
        request_header -Authorization
        reverse_proxy {IP}:{origin} {{
            header_up {USER} {{http.auth.user.id}}
        }}""",
            ),
        )
        adapted = json.loads(
            command(root, CADDY, "adapt", "--config", "Caddyfile").stdout
        )

        def handlers(data):
            if isinstance(data, list):
                for child in data:
                    yield from handlers(child)
            elif isinstance(data, dict):
                if "handler" in data:
                    yield data["handler"]
                for child in data.values():
                    yield from handlers(child)

        record["handlers"] = list(handlers(adapted["apps"]["http"]))
        record["input_sha256"] = sha(root / "Caddyfile")
        record["bcrypt"] = {"variant": digest[1:3], "cost": int(digest[4:6])}
        with process(
            root, [CADDY, "run", "--config", "Caddyfile"], record, secrets_used
        ):

            def connect():
                return tls.tls(ports["tls"], HOST, root / "ca.pem")

            with tls.wait_for(connect, 2) as sock:
                for key, pw in [
                    ("missing", None),
                    ("short", password[:-1]),
                    ("exact", password),
                    ("long", password + b"!"),
                    ("hop", password),
                    ("other_host", None),
                ]:
                    headers = [(USER, "untrusted"), (USER, "duplicate")]
                    if pw:
                        auth = token(name, pw)
                        secrets_used.append(auth)
                        headers.append(("Authorization", auth))
                    if key == "hop":
                        headers.append(("Connection", USER))
                    host = "other.test" if key == "other_host" else HOST
                    count = len(receipts)
                    with request(sock, "/", headers, host=host) as resp:
                        resp.read()
                        record[key] = {
                            "status": resp.status,
                            "restricted": resp.getheader("WWW-Authenticate")
                            == 'Basic realm="restricted"',
                            "origin": len(receipts) - count,
                        }
    record["result_secret_hits"] = hits(json.dumps(record).encode(), secrets_used)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    path = args.output
    seal = path.with_suffix(".plan.json")
    plan = {
        "cap_s": 8,
        "estimate_s": {"setup": 2, "interaction": 3, "cleanup": 1},
        "sha256": {"C": sha(CADDY)},
        "source": sha(Path(__file__)),
        "expected": "manual TLS, bcrypt default and restricted, missing and short 401, 72 bytes 200, credential removal, one verified ID",
        "observe": "73 bytes with matching prefix, Connection nomination and different Host",
    }
    require(
        plan["sha256"]["C"] == PIN and not path.exists(), "Caddy pin and fresh output"
    )
    if args.dry_run:
        return stage(seal, json.dumps(plan, indent=2) + "\n")
    require(json.loads(seal.read_text()) == plan, "dry run")
    record = {"plan_sha256": sha(seal)}
    then = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
            run(Path(tmp), record)
    finally:
        record["elapsed_s"] = time.monotonic() - then
        stage(path, json.dumps(record, indent=2) + "\n")


if __name__ == "__main__":
    main()
