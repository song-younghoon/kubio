#!/usr/bin/env python3
"""Local-only authentication lab. Run from the checkout, with OpenSSL on PATH."""

import argparse
import contextlib
import http.server
import json
import os
import secrets
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "tests"))
# Both helpers are from this checkout and use only the Python standard library.
import m27_reference as ref

import tls

HOST = "manual.test"
PLAN = {
    "case": ["cookie", "login", "gateway-off", "recovered", "reload", "rollback"],
    "status": [200, 302, 502, 200, 200, 200],
    "gateway": [1, 1, 0, 1, 1, 1],
    "business": [1, 0, 0, 1, 1, 1],
    "cap_s": 20,
}


def prepare(folder):
    folder.mkdir(mode=0o700)
    tls.openssl(folder)
    ports = dict(zip(["TLS", "HTTP", "ORIGIN", "AUTH"], tls.ports(4), strict=True))
    text = (HERE / "Caddyfile.in").read_text()
    for key, value in ports.items():
        text = text.replace(f"@{key}@", str(value))
    ref.stage(folder / "Caddyfile", text)
    ref.stage(
        folder / "Caddyfile.blocked",
        text.replace("        request_header -Cookie\n", ""),
    )
    ref.stage(folder / "ports.json", json.dumps(ports))
    print(f"--http-listen 127.0.0.1:{ports['HTTP']}")
    return ports


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        state = self.server.state
        if (
            self.server.role != "AUTH"
            or self.path != "/verify"
            or self.headers.get("Content-Length", "0") != "0"
        ):
            self.send_error(400)
            return
        state["gateway"] += 1
        if self.headers.get("Cookie") == state["session"]:
            self.send_response(204)
            self.send_header("Remote-User", state["user"])
            self.send_header("Remote-Groups", state["groups"])
        else:
            self.send_response(302)
            self.send_header("Location", "/login")
        self.end_headers()

    def do_POST(self):
        state = self.server.state
        state["business"] += 1
        body = self.rfile.read(min(int(self.headers.get("Content-Length", "0")), 1024))
        valid = (
            self.server.role == "ORIGIN"
            and self.path == "/api"
            and body == b"example"
            and self.headers.get_all("X-Authenticated-User") == [state["user"]]
            and self.headers.get_all("X-Authenticated-Groups") == [state["groups"]]
            and not {"cookie", "authorization"}.intersection(
                k.lower() for k in self.headers
            )
        )
        self.send_response(200 if valid else 400)
        self.end_headers()


@contextlib.contextmanager
def service(role, ports, state):
    import threading

    with http.server.ThreadingHTTPServer((ref.IP, ports[role]), Handler) as server:
        server.state, server.role = state, role
        t = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        t.start()
        try:
            yield
        finally:
            server.shutdown()
            t.join()


def exercise(folder, cli, kubio):
    ports = prepare(folder)
    origin = folder / "site.toml"
    cli = cli.resolve()
    kubio = kubio.resolve()
    options = ["--auth-input", "session", "--http-listen", f"127.0.0.1:{ports['HTTP']}"]
    ref.command(folder, cli, "inspect", "Caddyfile", *options)
    ref.command(folder, cli, "inspect", "Caddyfile.blocked", *options, ok=False)
    for name in ("site.toml", "next.toml", "restore.toml"):
        ref.command(
            folder,
            cli,
            "convert",
            "Caddyfile",
            *options,
            "--kubio",
            kubio,
            "--out",
            name,
        )
        ref.command(folder, kubio, "check", "-c", name)
        ref.require(ref.sha(folder / name) == ref.sha(origin), "different config")
    state = {
        "session": "id=" + secrets.token_hex(24),
        "user": secrets.token_hex(12),
        "groups": secrets.token_hex(12),
        "business": 0,
        "gateway": 0,
    }
    record = {
        "status": [],
        "gateway": [],
        "business": [],
        "config": ref.sha(origin),
        "source": ref.sha(folder / "Caddyfile"),
        "X": ref.sha(kubio),
        "cli": ref.sha(cli),
    }

    def post(approved=True):
        before = state.copy()
        with tls.wait_for(
            lambda: tls.tls(ports["TLS"], HOST, folder / "ca.pem")
        ) as sock:
            response = ref.request(
                sock,
                "/api",
                [("Cookie", state["session"])] if approved else [],
                b"example",
                HOST,
                "POST",
            )
            response.read()
            if not approved:
                ref.require(response.getheader("Location") == "/login", "redirect")
            record["status"].append(response.status)
        for k in ("gateway", "business"):
            record[k].append(state[k] - before[k])
        print(
            PLAN["case"][len(record["status"]) - 1],
            response.status,
            record["gateway"][-1],
            record["business"][-1],
        )

    with (
        service("ORIGIN", ports, state),
        ref.process(
            folder,
            [kubio, "run", "-c", origin],
            record,
            [state[k] for k in ("session", "user", "groups")],
        ),
    ):
        with service("AUTH", ports, state):
            post()
            post(False)
        post()
        with service("AUTH", ports, state):
            post()
            for name in ("next.toml", "restore.toml"):
                os.replace(folder / name, origin)
                ref.command(folder, kubio, "reload", "-c", origin)
                post()
    ref.require(
        all(record[k] == PLAN[k] for k in ("status", "gateway", "business"))
        and not record["log_secret_hits"]
        and not record["exit"],
        "demo",
    )
    return record


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare").add_argument("directory", type=Path)
    lab = commands.add_parser("exercise")
    lab.add_argument("--cli", type=Path, required=True)
    lab.add_argument("--kubio", type=Path, required=True)
    lab.add_argument("--output", type=Path)
    lab.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.directory)
    elif args.dry_run:
        if args.output:
            ref.stage(
                args.output.with_suffix(".plan.json"), json.dumps(PLAN, indent=2) + "\n"
            )
        print(json.dumps(PLAN))
    else:
        if args.output:
            ref.require(
                json.loads(args.output.with_suffix(".plan.json").read_bytes()) == PLAN
                and not args.output.exists(),
                "dry run first",
            )
        with tempfile.TemporaryDirectory() as tmp:
            result = exercise(Path(tmp) / "input", args.cli, args.kubio)
        if args.output:
            ref.stage(args.output, json.dumps(result, indent=2) + "\n")
