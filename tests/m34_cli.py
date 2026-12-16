"""Exercise the shipped client against a finite, private protocol fixture."""

import argparse
import hashlib
import json
import os
import socket
import subprocess
import tempfile
from pathlib import Path

RUN = "1" * 32
DATA = {
    "version": 1,
    "run_id": RUN,
    "capacity": 256,
    "oldest": None,
    "latest": 0,
    "overwritten": 0,
    "events": [],
}
WIRE = b"OK\n" + json.dumps(DATA).encode() + b"\n"
CASES = {
    "empty": (WIRE, [], 0),
    "future": (WIRE, ["--after", RUN + ":1"], 64),
    "restart": (WIRE, ["--after", "2" * 32 + ":300"], 4),
    "truncated": (WIRE[:-2], [], 3),
    "missing-terminator": (WIRE[:-1], [], 3),
    "oversize": (b"OK\n" + b"x" * 1048577, [], 3),
    "old": (b"invalid command\n", [], 3),
    "bad-length": (
        b"OK\n" + json.dumps(dict(DATA, latest=1, oldest=1)).encode() + b"\n",
        [],
        3,
    ),
    "malformed": (b"OK\n{}\n", [], 3),
    "missing": (None, [], 3),
    "negative": (None, ["--limit", "-1"], 64),
    "large": (None, ["--limit", "257"], 64),
    "bad-run": (None, ["--after", "x:0"], 64),
    "duplicate": (None, ["--host", "a.test", "--host", "b.test"], 64),
    "bad-host": (None, ["--host", "a.test:1234"], 64),
}


def trial(exe, root):
    os.chmod(root, 0o700)
    config = root / "x"
    # There need not be a valid configuration on disk.
    config.write_text("invalid pending revision")
    folder = root / ".kubio"
    folder.mkdir(mode=0o700)
    sock = folder / "x.sock"
    result = {}
    for key, (wire, flags, expected) in CASES.items():
        args = [exe, "cert", "events", "-c", config, "--json", *flags]
        with socket.socket(socket.AF_UNIX) as listener:
            if wire:
                listener.settimeout(2)
                listener.bind(str(sock))
                listener.listen()
            with subprocess.Popen(
                args, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            ) as p:
                try:
                    if wire:
                        c, _ = listener.accept()
                        with c:
                            c.settimeout(2)
                            assert c.makefile("rb").readline(32) == b"cert events\n"
                            try:
                                c.sendall(wire)
                            except (BrokenPipeError, ConnectionResetError):
                                assert key == "oversize"
                        sock.unlink()
                    out, err = p.communicate(timeout=3)
                finally:
                    if p.poll() is None:
                        p.kill()
                assert p.returncode == expected, key
                if expected in (0, 4):
                    payload = json.loads(out)
                    assert (
                        not err
                        and payload["next_cursor"] == RUN + ":0"
                        and not payload["events"]
                        and payload["missing"] is None
                    )
                    assert payload["gap"] == ("initial" if expected == 0 else "restart")
                else:
                    assert not out and err and b"invalid pending" not in err
                result[key] = {"exit": expected, "output": bool(out)}
    for command in ([exe, "--help"], [exe, "cert", "events", "--help"]):
        helptext = subprocess.check_output(command, timeout=3)
        assert all(
            x in helptext
            for x in (b"cert events", b"--after", b"--limit", b"--host", b"--json")
        )
    return result


def audit(path):
    result = json.loads(path.read_text())
    assert result == {
        k: {"exit": code, "output": code in (0, 4)} for k, (_, _, code) in CASES.items()
    }
    return list(result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--kubio", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    spec = {
        "cap_s": 10,
        "kubio": hashlib.sha256(args.kubio.read_bytes()).hexdigest(),
        "expected": {k: x[2] for k, x in CASES.items()},
        "expect": "No stdout on exit 3/64. Codes 0/4 validated JSON. Both help texts. Invalid pending configuration.",
    }
    seal = args.output.with_suffix(".plan.json")
    if args.dry_run:
        with seal.open("x") as f:
            print(json.dumps(spec, indent=2), file=f)
    else:
        assert json.loads(seal.read_text()) == spec and __debug__
        with tempfile.TemporaryDirectory(prefix="cli.") as d:
            report = trial(args.kubio, Path(d))
        with args.output.open("x") as f:
            print(json.dumps(report, indent=2), file=f)
        audit(args.output)
