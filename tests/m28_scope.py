"""Independent native controls for scope, errors and immediate recovery."""

import argparse
import http.server
import json
import os
import secrets
import tempfile
from pathlib import Path

import m27_reference as ref
from m27_reference import require, sha

import tls

PLAN = {
    "names": [
        "challenge-page",
        "failure",
        "other-session",
        "nominated-cookie",
        "duplicate-authorization",
        "other-site",
    ],
    "status": [401, 503, 200, 400, 400, 200],
    "auth": [1, 2, 3],
    "business": [3, 6],
    "groups": [False, True],
    "challenge": True,
    "page": True,
    "cap_s": 10,
}


def execute(base, exe):
    tls.openssl(base)
    port, plain = tls.ports(2)
    opaque = secrets.token_hex(20)
    row = {"auth": [], "business": [], "status": [], "groups": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            is_auth = self.path == "/check"
            ident = int(
                self.headers["X-Forwarded-Uri"][1:] if is_auth else self.path[1:]
            )
            row["auth" if is_auth else "business"].append(ident)
            reply = b"raw"
            self.send_response({1: 401, 2: 503, 3: 204}[ident] if is_auth else 200)
            if is_auth:
                self.send_header("WWW-Authenticate", "Session")
                if ident == 3:
                    reply = b""
            else:
                ok = self.headers.get("Remote-Groups") == opaque
                row["groups"].append(ok)
                if ok:
                    self.send_header("Remote-Groups", "preserved")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    with ref.web(Handler) as gateway, ref.web(Handler) as business:
        cfg = base / "site.toml"
        ref.stage(
            cfg,
            f"""[server]
http_listen="127.0.0.1:{plain}"
https_listen="127.0.0.1:{port}"
[[site]]
host="manual.test"
tls={{cert="leaf.pem",key="leaf.key"}}
errors={{401="custom"}}
[[site.route]]
proxy="http://127.0.0.1:{business}"
forward_auth={{url="http://127.0.0.1:{gateway}/check",strip_credentials=true}}
[[site]]
host="other.manual.test"
tls={{cert="leaf.pem",key="leaf.key"}}
proxy="http://127.0.0.1:{business}"
""",
        )
        row["config"] = sha(cfg)
        with ref.process(base, [exe, "run", "-c", cfg], row, [opaque]):
            for n in range(1, 7):
                host = "other.manual.test" if n == 6 else ref.HOST
                with tls.wait_for(
                    lambda host=host: tls.tls(port, host, base / "ca.pem")
                ) as sock:
                    headers = [("Remote-Groups", opaque)]
                    if n == 4:
                        headers.extend([("Connection", "Cookie"), ("Cookie", opaque)])
                    if n == 5:
                        headers.extend([("Authorization", opaque)] * 2)
                    response = ref.request(sock, f"/{n}", headers, host=host)
                    row["status"].append(response.status)
                    body = response.read()
                    if n == 1:
                        row["challenge"] = (
                            response.getheader("WWW-Authenticate") == "Session"
                        )
                        row["page"] = body == b"custom"
                    if n == 6:
                        row["preserved"] = (
                            response.getheader("Remote-Groups") == "preserved"
                        )
    return row


def audit(path):
    plan = json.loads(path.with_suffix(".plan.json").read_bytes())
    row = json.loads(path.read_bytes())
    require(
        plan == PLAN | {"source": sha(Path(__file__)), "X": row["X"]}
        and row["seal"] == sha(path.with_suffix(".plan.json")),
        "scope plan",
    )
    require(
        not row["exit"]
        and not row["log_secret_hits"]
        and row["preserved"]
        and all(
            row[k] == PLAN[k]
            for k in ("status", "auth", "business", "groups", "challenge", "page")
        ),
        "scope observations",
    )
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    parser.add_argument("--audit", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.audit:
        print(json.dumps(audit(args.audit)))
    else:
        cfg = args.output.with_suffix(".plan.json")
        exe = Path(os.environ["KUBIO"])
        plan = PLAN | {"source": sha(Path(__file__)), "X": sha(exe)}
        if args.dry_run:
            ref.stage(cfg, json.dumps(plan, indent=2) + "\n")
        else:
            require(
                json.loads(cfg.read_bytes()) == plan and not args.output.exists(),
                "plan",
            )
            with tempfile.TemporaryDirectory() as d:
                row = execute(Path(d), exe)
            ref.stage(
                args.output,
                json.dumps(row | {"X": sha(exe), "seal": sha(cfg)}, indent=2) + "\n",
            )
            audit(args.output)
