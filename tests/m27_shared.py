"""Recheck the authenticated prefix and a public fallback on one common origin."""

import argparse
import http.server
import json
import os
import tempfile
import time
import tomllib
from pathlib import Path

import m27_https as suite
import m27_reference as ref
from m27_reference import CADDY, HOST, IP, USER, hits, require, sha

import tls

# Name -> path, credential slot, expected status, expected user ordinal if forwarded.
CASES = {
    "denied": ["/private/", "wrong", 401, None],
    "verified": ["/private/item", "1", 200, 1],
    "public-exact": ["/private", "wrong", 200, None],
    "public-sibling": ["/privately", "1", 200, None],
    "verified-hop": ["/PRIVATE/x", "2", 200, 2],
}
MARKER = "static-response-marker"


def plan(files, hashes=None):
    return {
        "schema": "m27-shared-1",
        "sha256": hashes or {k: sha(v) for k, v in files.items()},
        "sources": {
            p.name: sha(p)
            for p in [
                Path(__file__),
                Path(suite.__file__),
                Path(ref.__file__),
                Path(tls.__file__),
            ]
        },
        "executables": {k: str(v) for k, v in files.items()},
        "cap_s": 10,
        "estimate_s": {"setup": 3, "exercise": 3, "cleanup": 1},
        "cases": CASES,
        "expected": "Single HTTPS site, both handles share a loopback destination. Protected 401 without dispatch or exactly one verified ID. Public origin receives neither credentials nor ID. Duplicate ID attempts. Connection nomination on last request. Kubio also receives all 3 underscore aliases.",
        "difference": "Only a constant, non-identity test marker is returned by the origin. Caddy passes the field, Kubio removes the reserved header.",
    }


def exercise(root, files, record):
    tls.openssl(root)
    accounts = suite.Accounts(root, "mixed", record)
    indices = {v: k for k, v in accounts.names.items()}
    ports = dict(zip(["tls", "admin", "http"], tls.ports(3), strict=True))
    record["ports"] = ports
    receipts = record["receipts"] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            key = self.headers["X-Case"]
            require(key in CASES, "case ID")
            receipts.append(
                {
                    "case": key,
                    "arm": arm,
                    "port": self.server.server_port,
                    "path_ok": self.path == CASES[key][0],
                    "identities": [
                        indices.get(v, -1) for v in self.headers.get_all(USER, [])
                    ],
                    "aliases": sum(
                        len(self.headers.get_all(k, [])) for k in suite.ALIASES
                    ),
                    "credentials": len(self.headers.get_all("Authorization", [])),
                }
            )
            self.send_response(200)
            self.send_header(USER, MARKER)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"OK")

    with ref.web(Handler) as port:
        ports.update(protected=port, public=port)
        cfg = record["config"] = suite.convert(root, files, ports, accounts, 1)
        routes = tomllib.loads((root / "v1.toml").read_text())["site"][0]["route"]
        require(
            [r["proxy"] for r in routes] == [f"http://{IP}:{port}"] * 2,
            "common destination",
        )
        (root / "v1.Caddyfile").replace(root / "Caddyfile")
        for arm in "CX":
            binary = files[arm]
            row = record[arm] = {"clients": {}}
            opts = ["--config", "Caddyfile"] if arm == "C" else ["-c", "v1.toml"]
            row["run_sha256"] = sha(root / opts[-1])
            require(
                row["run_sha256"]
                == cfg["input_sha256" if arm == "C" else "generated_sha256"],
                "activation bytes",
            )
            with ref.process(root, [binary, "run", *opts], row, accounts.secrets):

                def connect():
                    return tls.tls(ports["tls"], HOST, root / "ca.pem")

                with tls.wait_for(connect, 2) as sock:
                    row["tls"] = sock.version()
                    for k, (path, slot, _, _) in CASES.items():
                        fields = accounts.headers(
                            k, {"credential": slot, "hop": k == "verified-hop"}
                        )
                        if arm == "X":
                            fields.extend((a, "forged") for a in suite.ALIASES)
                        with ref.request(sock, path, fields) as response:
                            body = response.read()
                            values = response.headers.get_all(USER, [])
                            row["clients"][k] = {
                                "status": response.status,
                                "challenge": response.getheader("WWW-Authenticate")
                                == 'Basic realm="restricted"',
                                "body_ok": body
                                == (b"OK" if response.status == 200 else b""),
                                "id_fields": len(values),
                                "marker_only": values == [MARKER],
                                "secret_hits": hits(
                                    repr(response.getheaders()).encode() + body,
                                    accounts.secrets,
                                ),
                            }
    return accounts.secrets


def audit(file):
    seal = file.with_suffix(".plan.json")
    expected = json.loads(seal.read_bytes())
    ledger = json.loads(file.read_bytes())
    ports = ledger["ports"]
    cfg = ledger["config"]
    require(
        ledger["seal"] == sha(seal)
        and expected == plan(expected["executables"], expected["sha256"])
        and expected["sha256"]["C"] == ref.PIN,
        "sealed plan",
    )
    require(
        0 < ledger["elapsed_s"] < 10
        and not ledger["secret_hits"]
        and ports["protected"] == ports["public"],
        "budget and identity",
    )
    require(
        cfg["checked_sha256"] == cfg["generated_sha256"] == cfg["repeat_sha256"]
        and cfg["hashes_equal"]
        and cfg["mode"] == "0600"
        and not cfg["secret_hits"],
        "safe conversion",
    )
    receipts = ledger["receipts"]
    require(len(receipts) == 8, "total receipts")
    for arm in "CX":
        row = ledger[arm]
        require(
            not row["exit"]
            and not row["log_secret_hits"]
            and row["tls"] in ("TLSv1.2", "TLSv1.3")
            and row["run_sha256"]
            == cfg["input_sha256" if arm == "C" else "generated_sha256"]
            and set(row["clients"]) == set(CASES),
            "activation and process",
        )
        for k, (_, _, code, account) in CASES.items():
            actual = row["clients"][k]
            marker = code == 200 and arm == "C"
            require(
                actual["status"] == code
                and actual["challenge"] == (code == 401)
                and actual["body_ok"]
                and not actual["secret_hits"]
                and actual["id_fields"] == int(marker)
                and actual["marker_only"] == marker,
                k + " response",
            )
            seen = [r for r in receipts if r["arm"] == arm and r["case"] == k]
            require(len(seen) == int(code == 200), k + " count")
            if seen:
                (r,) = seen
                require(
                    r["identities"] == ([account] if account else [])
                    and not r["credentials"]
                    and not r["aliases"]
                    and r["path_ok"]
                    and r["port"] == ports["public"],
                    k + " upstream",
                )
    return {
        "cases": len(CASES),
        "per_arm_receipts": 4,
        "per_arm_ids": 2,
        "secret_hits": 0,
        "unauthorized_dispatch": 0,
        "public_id": 0,
        "alias_forwarded": 0,
        "response_markers": {"C": 4, "X": 0},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--output", type=Path)
    group.add_argument("--audit", type=Path)
    parser.add_argument("--cli", type=Path)
    parser.add_argument("--kubio", type=Path)
    parser.add_argument("--caddy", type=Path, default=CADDY)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.output:
        files = {
            "C": args.caddy.resolve(),
            "X": args.kubio.resolve(),
            "cli": args.cli.resolve(),
        }
        require(
            files["C"] == CADDY and sha(CADDY) == ref.PIN and not args.output.exists(),
            "pin and new path",
        )
        seal = args.output.with_suffix(".plan.json")
        expected = plan(files)
        if args.dry_run:
            return ref.stage(seal, json.dumps(expected, indent=2) + "\n")
        require(json.loads(seal.read_bytes()) == expected, "dry run required")
        record = {"seal": sha(seal)}
        start = time.monotonic()
        with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
            material = exercise(Path(tmp), files, record)
        record["elapsed_s"] = round(time.monotonic() - start, 5)
        require(
            not hits(json.dumps(record).encode() + seal.read_bytes(), material),
            "redaction",
        )
        record["secret_hits"] = 0
        ref.stage(args.output, json.dumps(record, indent=2) + "\n")
    print(json.dumps(audit(args.audit or args.output), sort_keys=True))


if __name__ == "__main__":
    main()
