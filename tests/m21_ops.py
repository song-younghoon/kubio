"""Run the operator example on OS assigned local ports with a real staging file."""

import argparse
import hashlib
import http.client
import json
import os
import subprocess
import tempfile
import time
from contextlib import ExitStack, closing
from pathlib import Path

from core import EXAMPLES, cli, port, run

EXAMPLE = EXAMPLES / "operations.toml"
ORIGIN = Path(os.environ.get("KUBIO_WORK", ".")) / "origin20-target/release/rust-origin"


def exercise(folder, data):
    def stop(p):
        if p.poll() is None:
            p.terminate()
            p.wait(1)

    with ExitStack() as stack:
        address = port()
        config = EXAMPLE.read_text().replace(":18081", f":{address}")
        sources = []
        for i in range(3):
            source = subprocess.Popen(
                [ORIGIN], stdout=subprocess.PIPE, env={**os.environ, "TOKIO_WORKER_THREADS": "2"}
            )
            stack.callback(stop, source)
            sources.append(source)
            bind = source.stdout.readline().decode().strip()
            assert bind.startswith("127.0.0.1:")
            config = config.replace(f"127.0.0.1:{19001 + i}", bind)
        data["config"] = config
        file = folder / "app.toml"
        candidate = folder / "new.toml"
        cli(EXAMPLE, "check")
        file.write_text(config)
        cli(file, "check")
        log = folder / "logs"
        running = stack.enter_context(run(file, address, stack.enter_context(log.open("wb"))))

        def sample(label, generation, expected):
            end = time.monotonic() + 1.5
            while time.monotonic() < end:
                s = json.loads(cli(file, "status"))
                if s["state"] == expected and not s["active_requests"] and not s["retired_generations"]:
                    break
                time.sleep(0.004)
            else:
                raise TimeoutError(label)
            assert s["generation"] == generation and s["ready"] == s["live"] == 1
            data[label] = s

        with closing(http.client.HTTPConnection("127.0.0.1", address, timeout=1)) as conn:

            def verify(revision, status):
                for path in ("/s", "/t"):
                    conn.request("GET", path, headers={"Host": "localhost"})
                    resp = conn.getresponse()
                    body = resp.read()
                    assert resp.status == status
                    assert resp.getheader("x-revision") == revision
                    if status == 200:
                        assert body == b"0123456789abcdef" * 64
                    data["calls"].append([path, revision, resp.status, conn.sock.getsockname()[1]])

            sample("initial", 1, "ready")
            verify("A", 200)
            for gen, rev in [(2, "B"), (3, "A")]:
                candidate.write_text(config.replace('"A"', f'"{rev}"'))
                cli(candidate, "check")
                candidate.replace(file)
                cli(file, "reload")
                sample(rev, gen, "ready")
                verify(rev, 200)
            for p in sources:
                stop(p)
            sample("offline", 3, "unavailable")
            verify("A", 503)
            sample("end", 3, "unavailable")
            data["metrics"] = cli(file, "metrics").decode()
        assert b"draining" in cli(file, "stop")
        data["exit"] = running.wait(2)
        data["log"] = [json.loads(row) for row in log.read_text().splitlines()]
        data["clean"] = (
            all(p.poll() is not None for p in sources) and not (folder / ".kubio/app.toml.sock").exists()
        )


def validate(data):
    assert data["clean"] and data["exit"] == 0 and data["log"][-1]["tasks"] == 0
    assert len({row[-1] for row in data["calls"]}) == 1
    text = data["metrics"]
    hist = "kubio_request_duration_microseconds"
    assert f"# TYPE {hist} histogram" in text
    fields = dict(line.split() for line in text.splitlines() if line.startswith("kubio_"))
    counts = [
        int(fields[f'{hist}_bucket{{le="{b}"}}'])
        for b in (100, 500, 1000, 5000, 10000, 100000, 1000000, "+Inf")
    ]
    assert sorted(counts) == counts and counts[-1] == int(fields[f"{hist}_count"]) == 8
    assert int(fields[f"{hist}_sum"]) == sum(
        row["elapsed_us"] for row in data["log"] if row["event"] == "access"
    )
    for name, value in {
        "2xx": 6,
        "5xx": 2,
        "aborted": 0,
        "completed_total": 8,
        "active_requests": 0,
        "upstream_in_use": 0,
        "generation": 3,
        "upstream_no_healthy_total": 2,
    }.items():
        assert data["end"][name] == value == int(fields[f"kubio_{name}"]), name
    print("operations.toml A-B-A on one socket, all down, histogram and log agree, clean stop")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    seal = args.output.with_suffix(".plan.json")
    if args.dry_run:
        plan = {
            "actions": "check, A-B-A on one connection, stop all origins, two 503, check histograms, stop",
            "cap": 12,
            "hashes": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (EXAMPLE, ORIGIN)},
        }
        with seal.open("x") as f:
            json.dump(plan, f)
    elif args.check:
        validate(json.loads(args.output.read_bytes()))
    else:
        raw = {"plan": json.loads(seal.read_bytes()), "calls": []}
        with tempfile.TemporaryDirectory() as tmp, args.output.open("x") as f:
            try:
                exercise(Path(tmp), raw)
                validate(raw)
            finally:
                json.dump(raw, f)
