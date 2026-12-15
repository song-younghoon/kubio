"""One TLS connection survives a stream reset and a generation swap.

PYTHONPATH=bench KUBIO=/.../kubio-B python3 -B tests/m21_mux.py --output mux.json --dry-run
Repeat without --dry-run to run and use --audit mux.json for offline verification.
"""

import argparse
import asyncio
import copy
import json
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import m18_mux as mux
from experiment import checkpoint, digest
from m8 import expire, work
from m8_report import require

import tls

LIMIT = 15
BINARY = tls.SERVER


def plan():
    return {
        "sha256": digest(BINARY),
        "inputs": {
            p.name: digest(p)
            for p in (Path(__file__), Path(tls.__file__), Path(mux.__file__))
        },
        "budget_s": LIMIT,
        "estimate_s": 2,
        "protocols": list(mux.IDS),
        "steps": [
            "open two streams on one verified connection to generation 1",
            "cancel one and observe its upstream disconnect and permit release",
            "reload to a second origin with different request and response headers",
            "finish a new stream before releasing the first generation sibling",
            "verify 1 aborted and 2 completed, 0 active, waiting, held and retired",
            "terminate each fixture and verify exit, log and control socket cleanup",
        ],
    }


def config(plain, secure, upstream, certs, generation):
    base = mux.config(plain, secure, upstream, certs).replace(
        "http3 = true", "http3 = true\naccess_log = true\n[server.limits]\ngrace_s = 3"
    )
    return (
        base
        + f'''request_headers = {{ x-m21-gen = "{generation}" }}
response_headers = {{ x-m21-gen = "{generation}" }}
'''
    )


class ReloadFixture(mux.Fixture):
    async def exercise(self, folder, send, cancel, wait):
        cfg = folder / "kubio.toml"

        def issue(stream, label):
            if label == "next":
                cfg.write_text(self.row["new_config"])
                start = time.monotonic_ns()
                subprocess.run(
                    [BINARY, "reload", "-c", cfg],
                    timeout=2,
                    capture_output=True,
                    check=True,
                )
                self.row["reload_ns"] = time.monotonic_ns() - start
                self.row["after_reload"] = mux.status(folder)
            send(stream, label)

        await super().exercise(folder, issue, cancel, wait)
        for reply in self.row["responses"]:
            headers = self.replies[reply["stream"]][0]
            reply.update(
                revision=headers[b"x-m21-gen"].decode(),
                request_id=int(headers[b"x-request-id"]),
            )


def accept(fixture, origin):
    # Reuse the reset and sibling gates, but keep distinct upstream ledgers.
    handler = copy.copy(fixture)
    handler.row = fixture.row[origin] = {"calls": [], "errors": []}

    async def serve(reader, writer):
        await mux.serve({p: handler for p in mux.IDS}, reader, writer)

    return serve


async def trial(root, proto, client, result):
    folder = root / proto
    folder.mkdir()
    cfg = folder / "kubio.toml"
    control = folder / ".kubio/kubio.toml.sock"
    fixture = ReloadFixture(proto)
    row = result[proto] = fixture.row
    async with (
        await asyncio.start_server(accept(fixture, "old"), mux.IP, 0) as old,
        await asyncio.start_server(accept(fixture, "new"), mux.IP, 0) as new,
    ):
        plain, secure = tls.ports(2)
        for i, (source, server) in enumerate((("old", old), ("new", new)), 1):
            port = server.sockets[0].getsockname()[1]
            row[source + "_config"] = config(plain, secure, port, root, i)
        cfg.write_text(row["old_config"])
        with mux.process([BINARY, "run", "-c", cfg], folder, mux.PROXY, False) as child:
            row["pid"] = child.pid
            while True:
                require(child.poll() is None, "mux startup")
                if control.is_socket():
                    row["ready"] = mux.status(folder)
                    if row["ready"]["state"] == "ready":
                        break
                await asyncio.sleep(0.005)
            await client(fixture, folder, secure, root / "ca.pem")
            while True:
                row["final"] = state = mux.status(folder)
                if all(
                    state[key] == 0
                    for key in (
                        "active_requests",
                        "connections",
                        "retired_generations",
                        "upstream_in_use",
                        "upstream_waiting",
                    )
                ):
                    break
                await asyncio.sleep(0.005)
        row["exit"] = child.returncode
        row["control_removed"] = not control.exists()
        log = (folder / "server.log").read_text().splitlines()
        records = [json.loads(line) for line in log if line.startswith("{")]
        for event in ("access", "shutdown", "reload"):
            row[event] = [record for record in records if record.get("event") == event]


def validate(row, proto):
    combined = {
        **row,
        "calls": row["old"]["calls"] + row["new"]["calls"],
        "errors": row["old"]["errors"] + row["new"]["errors"],
    }
    mux.validate_stream(combined, proto)
    require(row["exit"] == 0 and row["control_removed"], "termination")
    require(
        row["ready"]["generation"] == 1 and row["ready"]["requests_total"] == 0,
        "initial generation",
    )
    for key, generation, active, retired in (
        ("overlap", 1, 2, 0),
        ("after_cancel", 1, 1, 0),
        ("after_reload", 2, 1, 1),
        ("final", 2, 0, 0),
    ):
        s = row[key]
        require(
            s["generation"] == generation
            and s["retired_generations"] == retired
            and s["active_requests"] == active
            and s["active_http" + proto[-1]] == active
            and s["upstream_in_use"] == active
            and s["upstream_waiting"] == 0,
            "generation or permit mismatch at " + key,
        )
    final = row["final"]
    require(
        final["requests_total"] == 3
        and final["completed_total"] == 3
        and final["aborted"] == 1
        and final["cancelled_total"] == 1
        and final["2xx"] == 2
        and final["reload_success_total"] == 1
        and final["reload_failure_total"] == 0
        and final["log_dropped_total"] == 0,
        "terminal or reload count",
    )
    (reload_event,) = row["reload"]
    (shutdown,) = row["shutdown"]
    require(
        reload_event["generation"] == 2
        and reload_event["success"]
        and shutdown["completed_total"] == shutdown["requests_total"] == 3
        and shutdown["pending"] == shutdown["forced"] == 0,
        "reload or shutdown event",
    )
    require(
        len(row["old"]["calls"]) == 2 and len(row["new"]["calls"]) == 1, "wrong origin"
    )
    for revision, origin in (("1", "old"), ("2", "new")):
        require(
            all(c["headers"]["x-m21-gen"] == revision for c in row[origin]["calls"]),
            "old or new upstream header",
        )
    access = {entry["request_id"]: entry for entry in row["access"]}
    require(len(row["access"]) == 3 and set(access) == {1, 2, 3}, "access log coverage")
    for res in row["responses"]:
        revision = "2" if res["label"] == "next" else "1"
        outcome = "cancelled" if res["label"] == "cancel" else "response"
        entry = access[res["request_id"]]
        require(
            res["revision"] == revision
            and entry["generation"] == int(revision)
            and entry["outcome"] == outcome
            and entry["status"] == 200
            and entry["retries"] == 0,
            "header, generation or final outcome",
        )


async def run(result):
    with tempfile.TemporaryDirectory(dir=work(), prefix="mux21.") as tmp:
        root = Path(tmp)
        tls.openssl(root)
        result["ca_sha256"] = digest(root / "ca.pem")
        for proto, client in (("h2", mux.http2), ("h3", mux.http3)):
            await trial(root, proto, client, result)
            validate(result[proto], proto)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--audit", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    path = args.audit or args.output
    seal = path.with_suffix(".plan.json")
    if args.audit:
        result = json.loads(path.read_text())
        require(
            result["plan"] == json.loads(seal.read_text())
            and result["complete"]
            and 0 < result["elapsed_s"] <= LIMIT,
            "mux plan, completion or budget",
        )
        for proto in mux.IDS:
            validate(result[proto], proto)
    else:
        start = time.monotonic()
        require(not path.exists(), "new mux output required")
        expected = plan()
        if args.dry_run:
            require(not seal.exists(), "mux plan exists")
            checkpoint(seal, expected)
            print(json.dumps(expected, indent=2))
            return
        require(
            json.loads(seal.read_text()) == expected, "mux inputs changed since dry-run"
        )
        result = {"plan": expected, "complete": False}
        old = signal.signal(signal.SIGALRM, expire)
        signal.setitimer(signal.ITIMER_REAL, LIMIT - 2 - (time.monotonic() - start))
        try:
            asyncio.run(asyncio.wait_for(run(result), 10))
            result["complete"] = True
        except BaseException as exc:
            result["error"] = repr(exc)
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)
            result["elapsed_s"] = time.monotonic() - start
            result["remaining_pids"] = [
                r["pid"]
                for p in mux.IDS
                if "pid" in (r := result.get(p, {}))
                and Path(f"/proc/{r['pid']}").exists()
            ]
            checkpoint(path, result)
        require(time.monotonic() - start <= LIMIT, "mux budget")
    require(not result["remaining_pids"], "surviving fixture")
    print(
        "h2, h3 reset, reload, terminal accounting and cleanup OK", result["elapsed_s"]
    )


if __name__ == "__main__":
    main()
