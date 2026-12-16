"""M31 loopback HTTPS transport, rolling exclusion, shared hosts and reload."""

import argparse
import contextlib
import http.server
import json
import os
import tempfile
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import h2.connection
import m27_reference as ref
import m30_faults as m30
from m27_reference import CADDY, HOST, IP, hits, require, sha, stage
from m28_fault_peers import listen
from m31_life_verify import ALL, GATED, H2, SHARED, SLOTS, TRIALS, audit, plan

import tls

ROUTES = {
    "orders": "5s",
    "dial": "5s",
    "cut": "5s",
    "live": "5s",
    "race": "1200ms",
    "gen": "2s",
}


def source(ports, v, shared=False):
    branches = []
    verify = "verify2" if v == 2 else "verify"
    for name, duration in ({"one": "5s", "two": "3s"} if shared else ROUTES).items():
        code = name not in ("orders", "dial", "cut")
        opts = []
        if name == "gen":
            opts += [
                "health_uri /ready",
                "health_interval 100ms",
                "health_timeout 80ms",
            ]
            if v == 2:
                duration = "4s"
        opts.append("fail_duration " + duration)
        if code:
            opts.append("unhealthy_status 503")
        if name == "race":
            opts.append("max_fails 2")
        policy = "\n                    ".join(opts)
        order = "BA" if name == "gen" and v == 2 else "AB"
        pair = "shared" if shared else name
        members = " ".join(f"{IP}:{ports[pair + side]}" for side in order)
        branches.append(f"""
        handle /api/{name} {{
            route {{
                forward_auth {IP}:{ports["auth"]} {{
                    uri /{verify}
                    copy_headers Remote-User>X-Authenticated-User Remote-Groups>X-Authenticated-Groups
                }}
                request_header -Authorization
                request_header -Cookie
                rewrite * /internal/{name}
                reverse_proxy {members} {{
                    lb_policy first
                    {policy}
                }}
            }}
        }}""")
    if v == 2:
        branches.reverse()
    return f"""{{
    admin {IP}:{ports["admin"]}
    persist_config off
    auto_https off
    grace_period 3s
    servers {{
        protocols h1 h2
    }}
}}
https://{HOST}:{ports["tls"]} {{
    bind {IP}
    tls leaf.pem leaf.key
    route {{{"".join(branches)}
        handle {{
            respond "not found" 404
        }}
    }}
}}
"""


def native(ports):
    pools = routes = ""
    for name, duration in {
        "one": 5000,
        "two": 3000,
        "slot": 3000,
        "slow": 3000,
    }.items():
        pair = "shared" if name in ("one", "two") else name
        targets = json.dumps([f"http://{IP}:{ports[pair + k]}" for k in "AB"])
        probes = 'health_path="/ready"\nhealth_interval_ms=80' if name == "slot" else ""
        pools += f"""
[upstream.{name}]
targets={targets}
balance="first"
passive_health=false
fail_duration_ms={duration}
unhealthy_status=["503"]
max_in_flight=1
header_timeout_ms={400 if name == "slow" else 3000}
{probes}
"""
        routes += f"""
[[site.route]]
path="/api/{name}"
rewrite="/internal/{name}"
upstream="{name}"
preserve_host=true
[site.route.forward_auth]
url="http://{IP}:{ports["auth"]}/verify"
strip_credentials=true
copy_headers={{ Remote-User="X-Authenticated-User", Remote-Groups="X-Authenticated-Groups" }}
"""
    return f"""[server]
http_listen="{IP}:{ports["http"]}"
https_listen="{IP}:{ports["tls"]}"
{pools}
[[site]]
host="{HOST}"
tls={{cert="leaf.pem",key="leaf.key"}}
{routes}
"""


class Trial(m30.ProxyLab):
    def __init__(self, root, ports, name, tools, row):
        self.name = name
        self.caddy = name in ("C", "shared-C")
        self.gates = {k: threading.Event() for k in (*GATED, "client-reset")}
        super().__init__(root, ports, "C" if self.caddy else "K", tools, row)
        row["states"] = {}

    def handler(self, pair, side):
        lab = self

        class Handler(super().handler(side)):
            def reply(self, row, code, length=0, extra=()):
                if pair != "auth" and "id" in row:
                    key = next(k for k, i in lab.ids.items() if row["id"] == i)
                    if key == "client-reset":
                        lab.gates[key].set()
                        self.closed(row)
                        return
                    if key in GATED:
                        lab.gates[key].set()
                        require(lab.release[key].wait(5), "response gate")
                    if key in (
                        *GATED,
                        "down",
                        "changed-failure",
                        "shared-fail",
                        "h2-three",
                    ):
                        code = 503
                super().reply(row, code, length, extra)

            def do_GET(self):
                try:
                    super().do_GET()
                finally:
                    if pair != "auth" and self.path != "/ready":
                        # A separate listener pair per pool, independent of requested URI.
                        request_id = int(self.path.partition("?i=")[2])
                        for item in lab.data["business"]:
                            if item["id"] == request_id:
                                item.setdefault("pair", pair)

            do_POST = do_GET

        return Handler

    def state(self, label):
        if self.caddy:
            return
        cfg = tomllib.loads(self.cfg.read_text())
        names = sorted(cfg["upstream"])
        routes = cfg["site"][0]["route"]
        status = json.loads(self.cmd(self.kubio, "status", "-c", self.cfg).stdout)
        group = self.data["states"][label] = {}
        for route in routes:
            if "upstream" not in route:
                continue
            idx = names.index(route["upstream"])
            p = status["passive_policies"][idx]
            targets = p["targets"]
            name = route["rewrite"].split("/")[-1]
            group[name] = {
                "us": self.now(),
                "max_fails": p["max_fails"],
                "duration": p["fail_duration_ms"],
                **{
                    k: [t[v] for t in targets]
                    for k, v in (
                        ("active", "active_up"),
                        ("excluded", "excluded"),
                        ("counts", "failures"),
                        ("remaining", "remaining_ms"),
                        ("contributions", "contributions"),
                    )
                },
            }

    def request(self, key, sock=None):
        super().request(key, sock)
        if sock is None and key in ("full", "shared-other") and not self.caddy:
            self.state(key)

    def marked(self, k, conn=None):
        self.request(k, conn)
        self.state(k)

    def reload(self, n):
        cfg = self.root / (f"v{n}.Caddyfile" if self.caddy else f"v{n}.toml")
        temp = self.root / "candidate"
        stage(temp, cfg.read_text())
        temp.replace(self.cfg)
        entry = {"version": n, "digest": sha(self.cfg), "start": self.now()}
        require(self.data["hashes"][str(n)] == entry["digest"], "reload hash")
        if self.caddy:
            result = self.cmd(
                CADDY,
                "reload",
                "--config",
                self.cfg,
                "--address",
                f"{IP}:{self.ports['admin']}",
                "--force",
            )
        else:
            result = self.cmd(self.kubio, "reload", "-c", self.cfg, ok=n != 3)
        entry.update(end=self.now(), rejected=bool(result.returncode))
        self.data["activated"].append(entry)

    def timing(self, anchor, offset, key):
        target = self.data["clients"][anchor]["end"] + offset
        self.data["events"][key] = target
        time.sleep(max(0, (target - self.now()) / 1e6))

    def reverse(self):
        with ThreadPoolExecutor(3) as pool:
            jobs = {}
            try:
                for k in GATED[:3]:
                    jobs[k] = pool.submit(self.request, k)
                    require(self.gates[k].wait(2), "admitted " + k)
                self.release["late3"].set()
                jobs["late3"].result()
                self.timing("late3", 350000, "second")
                self.release["late2"].set()
                jobs["late2"].result()
                self.marked("at-limit")
                self.timing("late3", 700000, "third")
                self.release["late1"].set()
                jobs["late1"].result()
            finally:
                for k in jobs:
                    self.release[k].set()
        self.timing("late3", 1375000, "oldest")
        self.marked("oldest-expired")
        self.timing("late3", 1725000, "second-expiry")
        self.marked("two-expired")

    def generations(self):
        with contextlib.ExitStack() as stack:
            keep = None if self.caddy else stack.enter_context(self.connect())
            self.request("down", keep)
            self.marked("before", keep)
            self.timing("down", 450000, "reload")
            self.reload(1)
            # Let the outgoing handler retire and require a complete new
            # probe after the reload acknowledgement on both servers.
            cut = self.data["activated"][-1]["end"]
            tls.wait_for(
                lambda: (
                    sum(
                        p.get("send", 0) > cut
                        and p["origin"] == "A"
                        and p["status"] == 200
                        for p in self.data["probes"]
                    )
                    >= 2
                ),
                1,
            )
            if not self.caddy:
                self.sample("same")
            self.marked("same", keep)
            self.timing("down", 2200000, "original-expiry")
            self.marked("expired", keep)
            if self.caddy:
                return
            with ThreadPoolExecutor(1) as pool:
                job = pool.submit(self.request, "old")
                try:
                    require(self.gates["old"].wait(2), "old app")
                    self.reload(2)
                    self.sample("overlap", used=1)
                    self.marked("changed", keep)
                finally:
                    self.release["old"].set()
                job.result()
            self.state("after-old")
            self.request("changed-failure", keep)
            self.reload(3)
            self.sample("rejected")
            # The disk candidate is invalid. Restore the verified v2 bytes
            # for status commands, without another reload.
            self.cfg.unlink()
            stage(self.cfg, (self.root / "v2.toml").read_text())
            self.marked("rejected", keep)
            self.reload(1)
            self.marked("rollback", keep)

    def cancel_during_proxy(self):
        # Cancel after the workload reached the origin and before headers.
        key = "client-reset"
        with self.connect("h2") as sock:
            c = self.client(key, sock)
            conn = h2.connection.H2Connection()
            conn.initiate_connection()
            conn.send_headers(
                1,
                [
                    (":method", "GET"),
                    (":scheme", "https"),
                    (":authority", HOST),
                    (":path", self.ticket(key)),
                    *self.fields(key),
                ],
                end_stream=True,
            )
            sock.sendall(conn.data_to_send())
            require(self.gates[key].wait(2), "origin admission")
            conn.reset_stream(1)
            c.update(end=self.now(), status="reset")
            sock.sendall(conn.data_to_send())
            tls.wait_for(
                lambda: any(
                    b["id"] == c["id"] and "closed" in b for b in self.data["business"]
                ),
                2,
            )
        self.state(key)

    def stream(self):
        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(self.request, "sse")
            try:
                tls.wait_for(
                    lambda: self.data["clients"].get("sse", {}).get("first"), 2
                )
                self.h2(H2)
                self.marked("after-h2")
            finally:
                self.release["sse"].set()
            job.result()

    def trial(self):
        shared = self.name in ("shared-C", "native")
        names = ["shared"] if shared else list(ROUTES)
        if self.name == "native":
            names += ["slot", "slow"]
        active = "slot" if shared else "gen"
        with contextlib.ExitStack() as stack:
            delayed = {}
            for name in ["auth"] + [pair + s for pair in names for s in "AB"]:
                pair, side = (
                    ("auth", "auth") if name == "auth" else (name[:-1], name[-1])
                )
                if pair == active:
                    self.ports[side] = self.ports[name]
                server = stack.enter_context(
                    http.server.ThreadingHTTPServer(
                        (IP, self.ports[name]),
                        self.handler(pair, side),
                        bind_and_activate=False,
                    )
                )
                server.server_bind()
                if not shared and name in ("auth", "dialA"):
                    delayed[name] = server
                else:
                    stack.enter_context(listen(server))
            self.data["startup"] = sha(self.cfg)
            opts = (
                [CADDY, "run", "--config"] if self.caddy else [self.kubio, "run", "-c"]
            )
            self.proc = stack.enter_context(self.supervised([*opts, self.cfg]))
            with tls.wait_for(self.connect, 3):
                pass
            if not self.caddy:
                self.sample("start", idle=True)
            if shared:
                for k in SHARED:
                    self.request(k)
                if not self.caddy:
                    with patch.object(
                        m30,
                        "NATIVE",
                        {k: v for k, v in SLOTS.items() if v[0] == "slot"},
                    ):
                        self.saturation()
                    self.marked("deadline")
                    self.request("after-deadline")
            else:
                self.request("auth-refused")
                stack.enter_context(listen(delayed["auth"]))
                self.request("auth-503")
                self.request("auth-403")
                self.h2(["h2-reset"])
                self.cancel_during_proxy()
                for k in [
                    "busy",
                    "after-busy",
                    "partial",
                    "after-partial",
                    "lost",
                    "after-lost",
                    "refused",
                    "after-refused",
                    "prefix",
                    "after-prefix",
                ]:
                    self.marked(k)
                    if k == "refused":
                        stack.enter_context(listen(delayed["dialA"]))
                self.stream()
                self.reverse()
                self.generations()
            if not self.caddy:
                self.sample("idle", idle=True)
        self.data["socket_removed"] = not self.socket.exists()


def exercise(root, tools, ledger):
    fields = ["tls", "http", "admin", "auth"] + [
        n + x for n in [*ROUTES, "shared", "slot", "slow"] for x in "AB"
    ]
    ports = dict(zip(fields, tls.ports(len(fields)), strict=True))
    tls.openssl(root)
    generated = ledger["generated"] = {}
    arms = ledger["arms"] = {}
    opts = ["--auth-input", "session", "--http-listen", f"{IP}:{ports['http']}"]
    for name in TRIALS:
        folder = root / name
        folder.mkdir()
        for filename in ("ca.pem", "leaf.pem", "leaf.key"):
            (folder / filename).write_bytes((root / filename).read_bytes())
        arms[name] = row = {}
        lab = Trial(folder, ports, name, tools, row)
        try:
            if lab.caddy:
                stage(lab.cfg, source(ports, 1, name == "shared-C"))
                for verb in ("adapt", "validate"):
                    lab.cmd(CADDY, verb, "--config", lab.cfg)
                stage(folder / "v1.Caddyfile", lab.cfg.read_text())
                row["hashes"]["1"] = sha(lab.cfg)
                if name == "shared-C":
                    out = folder / "blocked.toml"
                    command = lab.cmd(
                        tools["cli"],
                        "convert",
                        lab.cfg,
                        *opts,
                        "--kubio",
                        tools["kubio"],
                        "--out",
                        out,
                        "--format",
                        "json",
                        ok=False,
                    )
                    ledger["sharing_blocked"] = (
                        not out.exists()
                        and command.returncode == 2
                        and any(
                            i["code"] == "shared_passive"
                            for i in json.loads(command.stdout)["items"]
                        )
                    )
                    require(ledger["sharing_blocked"], "shared publication")
            elif name == "K":
                for v in ("1", "2"):
                    src = folder / ("v" + v + ".Caddyfile")
                    stage(src, source(ports, int(v)))
                    generated[v] = info = {"input": sha(src), "copies": []}
                    lab.cmd(tools["cli"], "inspect", src, *opts, "--format", "json")
                    for suffix in ("", "-again"):
                        out = folder / ("v" + v + suffix + ".toml")
                        lab.cmd(
                            tools["cli"],
                            "convert",
                            src,
                            *opts,
                            "--kubio",
                            tools["kubio"],
                            "--out",
                            out,
                        )
                        digest = sha(out)
                        lab.cmd(tools["kubio"], "check", "-c", out)
                        require(
                            sha(out) == digest and out.stat().st_mode & 0o777 == 0o600,
                            "check",
                        )
                        info["copies"].append(digest)
                    require(len(set(info["copies"])) == 1, "duplicate build")
                    row["hashes"][v] = digest
                (folder / "v1-again.toml").replace(lab.cfg)
                bad = folder / "v3.toml"
                stage(
                    bad,
                    native(ports).replace(
                        "fail_duration_ms=5000", "fail_duration_ms=0"
                    ),
                )
                lab.cmd(tools["kubio"], "check", "-c", bad, ok=False)
                row["hashes"]["3"] = sha(bad)
            else:
                stage(lab.cfg, native(ports))
                lab.cmd(tools["kubio"], "check", "-c", lab.cfg)
                row["hashes"]["1"] = sha(lab.cfg)
            lab.trial()
        finally:
            if hits(json.dumps(row).encode(), lab.private):
                row.clear()
                raise ValueError("discarded private receipt")


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("audit", "output", "kubio", "cli"):
        p.add_argument("--" + k, type=Path)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    if a.audit:
        print(json.dumps(audit(a.audit)))
        return
    out = a.output
    tools = {"kubio": a.kubio.resolve(), "cli": a.cli.resolve(), "caddy": CADDY}
    require(sha(CADDY) == ref.PIN and not out.exists(), "pin and fresh output")
    seal = out.with_suffix(".plan.json")
    spec = plan({k: {"path": str(v), "sha256": sha(v)} for k, v in tools.items()})
    if a.dry_run:
        return stage(seal, json.dumps(spec, indent=2) + "\n")
    require(json.loads(seal.read_text()) == spec, "dry run")
    data = {"seal": sha(seal)}
    start = time.monotonic()
    try:
        with (
            tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp,
            patch.object(m30, "ALL", ALL),
        ):
            exercise(Path(tmp), tools, data)
    finally:
        data["elapsed_s"] = round(time.monotonic() - start, 6)
        stage(out, json.dumps(data, indent=2) + "\n")
    print(json.dumps(audit(out)))


if __name__ == "__main__":
    main()
