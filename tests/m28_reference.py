"""Compare M27 legacy URLs with an actual Caddy 2.11.9 authentication gateway."""

import argparse
import http.server
import json
import secrets
import tempfile
from pathlib import Path

import m27_reference as ref

import tls

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "examples/m28/Caddyfile.in"


def run(root, binary, reference):
    tls.openssl(root)
    port, http_port = tls.ports(2)
    host = f"manual.test:{port}"
    session, token, user, groups, q = [secrets.token_hex(18) for _ in range(5)]
    secret = [session, token, user, groups, q]
    data = b"payload"
    path = "/submit?q=" + q
    auth, origin, client = [], [], []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            h = self.headers
            auth.append(
                {
                    "id": index,
                    "method": self.command,
                    "host": "site"
                    if h.get("Host") == host
                    else "target"
                    if h.get("Host") == f"127.0.0.1:{a}"
                    else "other",
                    "verify": self.path.split("?")[0] == "/verify",
                    "query": self.path == "/verify?q=" + q,
                    "bytes": int(h.get("Content-Length", 0)),
                    "forwarded_method": h.get("X-Forwarded-Method") == "POST",
                    "uri": h.get("X-Forwarded-Uri") == path,
                    "forwarded_host": h.get("X-Forwarded-Host") == host,
                    "proto": h.get("X-Forwarded-Proto") == "https",
                    "peer": h.get("X-Forwarded-For") == "127.0.0.1",
                    "auth": h.get("Authorization") == token,
                    "cookie": h.get("Cookie") == session,
                    "extra": "X-Extra" in h,
                }
            )
            self.send_response(204 if index == 1 else 403)
            self.send_header("Remote-User", user)
            self.send_header("Remote-Groups", groups)
            self.end_headers()

        def do_POST(self):
            h = self.headers
            origin.append(
                {
                    "id": index,
                    "method": self.command,
                    "body": self.rfile.read(int(h.get("Content-Length", 0))) == data,
                    "user": h.get("X-Authenticated-User") == user,
                    "groups": h.get("X-Authenticated-Groups") == groups,
                    "auth": "Authorization" in h,
                    "cookie": "Cookie" in h,
                }
            )
            self.send_response(200)
            self.end_headers()

    out = {
        "auth": auth,
        "origin": origin,
        "client": client,
        "binary": str(binary),
        "sha256": ref.sha(binary),
    }
    with ref.web(Handler) as o:
        with ref.web(Handler) as a:
            if reference:
                cfg = root / "Caddyfile"
                ref.stage(
                    cfg,
                    TEMPLATE.read_text()
                    .replace("@AUTH@", str(a))
                    .replace("@ORIGIN@", str(o))
                    .replace("@TLS@", str(port)),
                )
                ref.command(root, binary, "adapt", "--config", cfg)
                ref.command(root, binary, "validate", "--config", cfg)
                args = [binary, "run", "--config", cfg]
            else:
                cfg = root / "test.toml"
                ref.stage(
                    cfg,
                    f"""[server]
http_listen="127.0.0.1:{http_port}"
https_listen="127.0.0.1:{port}"
[[site]]
host="manual.test"
tls={{cert="leaf.pem",key="leaf.key"}}
[[site.route]]
forward_auth="http://127.0.0.1:{a}/verify"
proxy="http://127.0.0.1:{o}"
""",
                )
                args = [binary, "run", "-c", cfg]
            out["config"] = ref.sha(cfg)
            with ref.process(root, args, out, secret):

                def post():
                    with tls.wait_for(
                        lambda: tls.tls(port, "manual.test", root / "ca.pem")
                    ) as s:
                        res = ref.request(
                            s,
                            path if index != 3 else "/submit",
                            [
                                ("Cookie", session),
                                ("Authorization", token),
                                ("X-Extra", "yes"),
                            ],
                            data,
                            host,
                            "POST",
                        )
                        client.append({"id": index, "status": res.status})
                        res.read()

                for index in (1, 2):
                    post()
        index = 3
        outage = {}
        with ref.process(root, args, outage, secret):
            post()
        out["outage"] = outage
        ref.require(
            not any(
                [
                    out["exit"],
                    out["log_secret_hits"],
                    outage["exit"],
                    outage["log_secret_hits"],
                ]
            ),
            "process diagnostics",
        )
    ref.require(not ref.hits(json.dumps(out).encode(), secret), "evidence")
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--kubio", type=Path, required=True)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    if args.dry_run:
        print(
            json.loads((ROOT / "bench/results/m28/plan.json").read_text())["reference"]
        )
    else:
        rows = {}
        for name, path in [("C", ref.CADDY), ("legacy", args.kubio.resolve())]:
            with tempfile.TemporaryDirectory() as d:
                rows[name] = run(Path(d), path, name == "C")
        ref.stage(args.output, json.dumps(rows, indent=2) + "\n")
