"""Private TLS exercise of native Basic policies, reload, admission and shutdown."""

import argparse
import json
import os
import secrets
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from argon2 import PasswordHasher
from m27_reference import (
    CADDY,
    HOST,
    IP,
    PIN,
    hasher,
    hits,
    process,
    request,
    require,
    sha,
    token,
)

import tls

IDLE = (
    "active_probes",
    "upstream_in_use",
    "upstream_waiting",
    "active_requests",
    "retired_generations",
    "upstream_open_connections",
    "auth_jobs_active",
)
EXPECTED = {
    "legacy": 200,
    "legacy-no-auth": 401,
    "file": 200,
    "file-no-auth": 401,
    "duplicate": 401,
    "overload": 503,
    "cancelled": 503,
    "recovered": 200,
}
PLAN = {
    "cap_s": 30,
    "estimate_s": {"setup": 5, "interaction": 10, "cleanup": 2},
    "expected": EXPECTED,
    "jobs": 2,
    "preconditions": "Two observed bcrypt verifications. Reject third Argon2id across reload. After disconnect retain permits until worker exit. Stop with jobs active.",
    "native": "fixed legacy with UTF-8 username and default kubio realm, list file access with explicit realm; bad configurations fail check + reload atomically",
    "idle": list(IDLE),
    "fd_growth_max": 1,
    "privacy": "synthetic material only, no secret in diagnostics, status, log or ledger",
}


def invalids(policy, user, digest):
    account = f'{{ user="{user}", hash="{digest}" }}'
    rows = {
        "empty": policy.replace(account, ""),
        "duplicate": policy.replace(account, f"{account},{account}"),
        "missing-user": policy.replace(f'user="{user}", ', ""),
        "missing-hash": policy.replace(f', hash="{digest}"', ""),
        "bad-second": policy.replace(
            account,
            account + "," + account.replace(user, user + "2").replace("$14$", "$31$"),
        ),
        "mixed": policy.replace(
            "algorithm=", f'user="{user}", hash="{digest}", algorithm='
        ),
        "wrong-algorithm": policy.replace("bcrypt", "argon2id"),
        "unknown-algorithm": policy.replace("bcrypt", "other"),
        "colon": policy.replace(user, user + ":"),
        "control": policy.replace(user, user + "\\t"),
        "realm-quote": policy.replace("team", 'invalid\\"'),
        "realm-newline": policy.replace("team", "unsafe\\r\\n"),
        "cost-low": policy.replace("$14$", "$03$"),
        "cost-high": policy.replace("$14$", "$31$"),
        "hash-alphabet": policy.replace(digest, digest[:-1] + "!"),
        "hash-length": policy.replace(digest, digest[:-2]),
        "marker": policy.replace(digest, "$2x$" + digest[4:]),
        "over-count": policy.replace(
            account, ",".join(account.replace(user, user + str(i)) for i in range(257))
        ),
        "bad-toml": policy.replace(digest, digest + '"'),
        "bad-type": policy.replace(f'user="{user}"', f'user=["{user}"]'),
        "unsafe-header": policy.replace(
            "algorithm=", 'user_header="Connection", algorithm='
        ),
        "static-id": policy.replace(
            "algorithm=", 'user_header="X-Authenticated-User", algorithm='
        ),
        "forward": policy + '\nforward_auth="http://127.0.0.1:9191/check"',
        "request-secret": policy + f'\nrequest_headers={{Authorization="{user}"}}',
        "request-id": policy + f'\nrequest_headers={{X-Authenticated-User="{user}"}}',
        "response-id": policy + f'\nresponse_headers={{X-Authenticated-User="{user}"}}',
    }
    require(
        len(set(rows.values())) == len(rows) and policy not in rows.values(), "mutation"
    )
    return rows


def trial(root, exe, row):
    start = time.monotonic_ns()

    def now():
        return (time.monotonic_ns() - start) // 1000

    tls.openssl(root)
    http, https = tls.ports(2)
    user = secrets.token_hex(16)
    legacy = "기존" + user
    password = secrets.token_hex(20).encode()
    digest = hasher(root, "bcrypt", password, 14)
    argon = PasswordHasher(time_cost=3, memory_cost=19456, parallelism=1).hash(password)
    private = [
        user,
        password,
        digest,
        argon,
        token(user, password)[6:],
        token(legacy, password)[6:],
    ]
    policy = f'basic_auth={{ algorithm="bcrypt", realm="team", users=[{{ user="{user}", hash="{digest}" }}] }}'
    folder = root / "public"
    folder.mkdir()
    (folder / "slow").write_text("private")
    config = root / "test.toml"
    sock = root / ".kubio/test.toml.sock"
    prefix = f"""[server]
http_listen="{IP}:{http}"
https_listen="{IP}:{https}"
access_log=true
[[site]]
host="{HOST}"
tls={{cert="leaf.pem", key="leaf.key"}}
[[site.route]]
path="/slow"
files={{ root="public" }}
"""
    suffix = f"""
[[site.route]]
path="/legacy"
basic_auth={{user="{legacy}", hash="{argon}"}}
respond={{status=200,body="old"}}
"""

    def write(value):
        config.write_text(prefix + value + suffix)
        return sha(config)

    def checked(command, valid):
        result = subprocess.run(
            [exe, command, "-c", config], check=False, capture_output=True, timeout=4
        )
        require(not hits(result.stdout + result.stderr, private), "diagnostic exposure")
        require(result.returncode == int(not valid), command)
        return result.returncode

    def connect():
        return tls.tls(https, HOST, root / "ca.pem")

    def call(label, path, auth=None, duplicate=False):
        fields = [] if auth is None else [("Authorization", token(auth, password))]
        if duplicate:
            fields *= 2
        with connect() as stream:
            resp = request(stream, path, fields)
            body = resp.read()
            challenge = resp.getheader("WWW-Authenticate")
            if resp.status == 401:
                expected = "team" if path == "/slow" else "kubio"
                require(challenge == f'Basic realm="{expected}"', "challenge")
            if resp.status == 200:
                require(body == (b"private" if path == "/slow" else b"old"), "body")
            row["requests"][label] = resp.status
            require(resp.status == EXPECTED[label], label)

    def sample(label, jobs, gen, idle=False):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if sock.exists():
                with socket.socket(socket.AF_UNIX) as control:
                    control.settimeout(1)
                    control.connect(str(sock))
                    control.sendall(b"status\n")
                    with control.makefile("rb") as reader:
                        require(reader.readline() == b"OK\n", "status")
                        status = reader.read()
                require(not hits(status, private), "admin exposure")
                s = json.loads(status)
                if (
                    s["generation"] == gen
                    and s.get("auth_jobs_active") == jobs
                    and (not idle or not any(s[f] for f in IDLE))
                ):
                    row["samples"][label] = {k: s[k] for k in (*IDLE, "generation")} | {
                        "us": now(),
                        "fd": len(os.listdir(f"/proc/{child.pid}/fd")),
                    }
                    return
            time.sleep(0.005)
        raise ValueError(label)

    def pair():
        streams = [connect(), connect()]
        for stream in streams:
            stream.sendall(
                f"GET /slow HTTP/1.1\r\nHost: {HOST}\r\nAuthorization: {token(user, password)}\r\n\r\n".encode()
            )
        return streams

    row.update(requests={}, samples={}, invalid={}, input_sha256=write(policy))
    checked("check", True)
    with process(root, [exe, "run", "-c", config], row, private) as child:
        sample("start", 0, 1, True)
        for name, bad in invalids(policy, user, digest).items():
            row["invalid"][name] = {
                "sha256": write(bad),
                "check": checked("check", False),
                "reload": checked("reload", False),
            }
        require(write(policy) == row["input_sha256"], "restore")
        sample("retained", 0, 1, True)
        call("legacy-no-auth", "/legacy")
        call("legacy", "/legacy", legacy)
        call("file-no-auth", "/slow")
        call("file", "/slow", user)
        call("duplicate", "/legacy", legacy, True)
        sample("before", 0, 1, True)
        first = pair()
        sample("running", 2, 1)
        checked("reload", True)
        sample("next-generation", 2, 2)
        call("overload", "/legacy", legacy)
        for stream in first:
            stream.close()
        row["disconnected_us"] = now()
        sample("disconnected", 2, 2)
        call("cancelled", "/legacy", legacy)
        sample("released", 0, 2, True)
        call("recovered", "/legacy", legacy)
        sample("idle", 0, 2, True)
        last = pair()
        sample("stopping", 2, 2)
        checked("stop", True)
        for stream in last:
            stream.close()
        child.wait(timeout=5)
        row.update(stop_us=now(), socket_removed=not sock.exists())
    row["secret_hits"] = hits(json.dumps(row).encode(), private)


def audit(row):
    require(
        row["exit"] == 0
        and row["log_secret_hits"] == row["secret_hits"] == 0
        and row["socket_removed"],
        "privacy or exit",
    )
    require(row["requests"] == EXPECTED, "requests")
    require(
        len(row["invalid"]) == 26
        and all(v["check"] == v["reload"] == 1 for v in row["invalid"].values()),
        "invalids",
    )
    s = row["samples"]
    idle = ["start", "retained", "before", "released", "idle"]
    require(all(not any(s[name][k] for k in IDLE) for name in idle), "idle")
    require(
        all(
            s[name]["auth_jobs_active"] == 2
            for name in ("running", "next-generation", "disconnected", "stopping")
        ),
        "admission",
    )
    require(
        [s[n]["generation"] for n in ("retained", "running", "next-generation", "idle")]
        == [1, 1, 2, 2],
        "generation",
    )
    require(
        s["running"]["us"]
        < s["next-generation"]["us"]
        < row["disconnected_us"]
        <= s["disconnected"]["us"]
        < s["released"]["us"]
        < s["stopping"]["us"]
        < row["stop_us"],
        "order",
    )
    require(s["idle"]["fd"] <= s["before"]["fd"] + 1, "FD")
    return {
        "invalid_pairs": len(row["invalid"]),
        "requests": row["requests"],
        "idle_fds": [s[n]["fd"] for n in idle],
        "active_after_disconnect": s["disconnected"]["auth_jobs_active"],
        "release_after_disconnect_ms": (s["released"]["us"] - row["disconnected_us"])
        / 1000,
        "secret_hits": 0,
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--audit", type=Path)
    p.add_argument("--output", type=Path)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    if a.audit:
        row = json.loads(a.audit.read_bytes())
        require(row["plan"] == sha(a.audit.with_suffix(".plan.json")), "plan")
        print(json.dumps(audit(row)))
        return
    exe = Path(os.environ["KUBIO"]).resolve()
    path = a.output.with_suffix(".plan.json")
    spec = PLAN | {
        "sha256": {"X": sha(exe), "C": sha(CADDY)},
        "source": sha(Path(__file__)),
    }
    require(sha(CADDY) == PIN and not a.output.exists(), "inputs")
    if a.dry_run:
        with path.open("x") as file:
            json.dump(spec, file, indent=2)
        return
    require(json.loads(path.read_bytes()) == spec, "dry-run")
    os.umask(0o077)
    row = {"plan": sha(path)}
    try:
        with tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp:
            trial(Path(tmp), exe, row)
        print(json.dumps(audit(row)))
    finally:
        with a.output.open("x") as file:
            json.dump(row, file, indent=2)


if __name__ == "__main__":
    main()
