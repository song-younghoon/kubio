"""Native Kubio only. A valid 65,520-byte replacement overflows when retaining a query."""

import argparse
import http.server
import json
import os
import secrets
import tempfile
import time
from pathlib import Path

import m27_reference as ref
from m27_reference import HOST, IP, hits, require, sha, stage

import tls

SIZE = 65520
CASES = {
    "before": ["/before", 414, []],
    "after": ["/after", 414, [204]],
    "denied": ["/after", 403, [403]],
    "control": ["/public", 200, []],
}


def plan(exe, digest):
    return {
        "schema": "m29-native-overflow-1",
        "kubio": exe,
        "sha256": digest,
        "sources": {
            p.name: sha(p)
            for p in (Path(__file__), Path(ref.__file__), Path(tls.__file__))
        },
        "estimate_s": {"setup": 2, "requests": 1, "cleanup": 1},
        "cap_s": 10,
        "path_bytes": SIZE,
        "retained_bytes": 63,
        "limit": 65534,
        "cases": CASES,
        "expect": "No business receipts. Only the public control returns the fixed fallback body.",
    }


def config(http, https, auth, app):
    def route(name):
        return f"""
[[site.route]]
path="/{name}"
proxy="http://{IP}:{app}"
rewrite="/{"a" * (SIZE - 1)}"
rewrite_before_auth={str(name == "before").lower()}
forward_auth={{url="http://{IP}:{auth}/verify", strip_credentials=true}}
"""

    return f"""[server]
http_listen="{IP}:{http}"
https_listen="{IP}:{https}"
access_log=true
[[site]]
host="{HOST}"
tls={{cert="leaf.pem", key="leaf.key"}}
{route("before")}{route("after")}
[[site.route]]
respond={{status=200,body="public"}}
"""


def trial(root, exe, row):
    tls.openssl(root)
    private = []
    row.update(cases={}, business=0, auth=0)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.server.server_port == auth:
                row["auth"] += 1
                h = self.headers
                require(
                    self.path == "/verify" + suffix
                    and h.get("X-Forwarded-Uri") == path + suffix
                    and h.get("X-Forwarded-Method") == "GET"
                    and h.get_all("Cookie") == ["s=" + cookie]
                    and h.get_all("Authorization") == ["Bearer " + token],
                    "gateway request",
                )
                status = 403 if case == "denied" else 204
                result["auth"].append(status)
            else:
                row["business"] += 1
                status = 500
            self.send_response(status)
            self.end_headers()

    with ref.web(Handler) as app, ref.web(Handler) as auth:
        plain, https = tls.ports(2)
        cfg = root / "site.toml"
        stage(cfg, config(plain, https, auth, app))
        row["config_sha256"] = sha(cfg)
        ref.command(root, exe, "check", "-c", cfg)
        require(sha(cfg) == row["config_sha256"], "config")
        with (
            ref.process(root, [exe, "run", "-c", cfg], row, private),
            tls.wait_for(lambda: tls.tls(https, HOST, root / "ca.pem"), 3) as sock,
        ):
            for case, (path, _, _) in CASES.items():
                result = row["cases"][case] = {"auth": []}
                marker, cookie, token = (secrets.token_hex(30) for _ in range(3))
                private.extend((marker, cookie, token))
                suffix = "?t=" + marker
                headers = [
                    ("Cookie", "s=" + cookie),
                    ("Authorization", "Bearer " + token),
                ]
                with ref.request(sock, path + suffix, headers) as response:
                    body = response.read()
                    result.update(
                        status=response.status,
                        fallback=body == b"public",
                        secret_hits=hits(
                            body + repr(response.getheaders()).encode(), private
                        ),
                    )
    require(not hits(json.dumps(row).encode(), private), "output privacy")


def audit(path):
    seal = path.with_suffix(".plan.json")
    spec, row = json.loads(seal.read_bytes()), json.loads(path.read_bytes())
    require(
        spec == plan(spec["kubio"], spec["sha256"]) and row["seal"] == sha(seal), "plan"
    )
    require(
        row["auth"] == 2
        and not row["business"]
        and not row["exit"]
        and not row["log_secret_hits"]
        and 0 < row["elapsed_s"] < spec["cap_s"],
        "lifetime and privacy",
    )
    require(
        row["cases"]
        == {
            key: {
                "auth": auth,
                "status": status,
                "fallback": key == "control",
                "secret_hits": 0,
            }
            for key, (_, status, auth) in CASES.items()
        },
        "transform isolation",
    )
    return {
        "overflow": 3,
        "public_control": 1,
        "auth_get": 2,
        "business": 0,
        "secret_hits": 0,
        "elapsed_s": row["elapsed_s"],
    }


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--kubio", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--audit", type=Path)
    args = parser.parse_args()
    if args.audit:
        print(json.dumps(audit(args.audit)))
        return
    if not args.output or not args.kubio:
        parser.error("use --output and --kubio or --audit")
    exe = args.kubio.resolve()
    path = args.output
    seal = path.with_suffix(".plan.json")
    spec = plan(str(exe), sha(exe))
    require(not path.exists(), "new output")
    if args.dry_run:
        return stage(seal, json.dumps(spec, indent=2) + "\n")
    require(json.loads(seal.read_bytes()) == spec, "dry run first")
    row = {"seal": sha(seal)}
    start = time.monotonic()
    try:
        with tempfile.TemporaryDirectory() as folder:
            trial(Path(folder), exe, row)
    finally:
        row["elapsed_s"] = round(time.monotonic() - start, 6)
        stage(path, json.dumps(row, indent=2) + "\n")
    print(json.dumps(audit(path)))


if __name__ == "__main__":
    main()
