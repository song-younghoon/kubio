"""Consume Kubio's bounded event history. No names or cursors go to the exporter."""

import argparse
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

CAPACITY = 256
KINDS = ("critical", "unavailable")
GAPS = ("overwritten", "restart")
KEYS = (*KINDS, *GAPS)
RISKS = (*KINDS, "warning", "normal", "preparing", "unmonitored")
STATE = "history.json"
OUTPUT = "kubio_history.prom"


def require(condition):
    if not condition:
        raise ValueError("invalid collection or state")


def integer(n):
    return type(n) is int and 0 <= n < 2**64


def parse(cursor):
    require(re.fullmatch("[a-f0-9]{32}:(0|[1-9][0-9]{0,19})", cursor))
    run, seq = cursor.split(":")
    require(integer(int(seq)))
    return run, int(seq)


def consume(old, reply, code):
    """An unfiltered full-capacity fetch always reaches the global tail."""
    run = reply["run_id"]
    end = reply["latest"]
    require(integer(end) and parse(reply["next_cursor"]) == (run, end))
    lost = max(0, end - CAPACITY)
    require(
        reply["version"] == 1
        and reply["capacity"] == CAPACITY
        and reply["has_more"] is False
        and reply["overwritten"] == lost
        and reply["oldest"] == (lost + 1 if end else None)
    )
    first = lost + 1
    gap, missing = "initial", None
    if old:
        former, seq = parse(old["cursor"])
        if run == former:
            require(seq <= end)
            missing = max(0, lost - seq)
            gap = "overwritten" if missing else "none"
            first = max(first, seq + 1)
        else:
            gap = "restart"
    require(
        reply["gap"] == gap
        and reply["missing"] == missing
        and code == (4 if gap in GAPS else 0)
    )
    counts = old["counts"].copy() if old else dict.fromkeys(KEYS, 0)
    require(isinstance(reply["events"], list))
    for seq, e in zip(range(first, end + 1), reply["events"], strict=True):
        require(e["seq"] == seq and e["run_id"] == run and e["risk"] in RISKS)
        if old and e["risk"] in KINDS:
            counts[e["risk"]] += 1
    if gap in GAPS:
        counts[gap] += 1
    return {
        "cursor": reply["next_cursor"],
        "counts": counts,
        "observed": old["observed"].copy() if old else dict.fromkeys(KEYS, 0),
        "success": time.time_ns() // 1_000_000,
    }


def fetch(old, config, kubio):
    cmd = [kubio, "cert", "events", "-c", config, "--json", "--limit", str(CAPACITY)]
    if old:
        cmd.extend(["--after", old["cursor"]])
    result = subprocess.run(
        cmd, check=False, timeout=4, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    require(result.returncode in (0, 4))
    return consume(old, json.loads(result.stdout), result.returncode)


@contextmanager
def locked(folder, private):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        root = os.fstat(fd)
        require(
            root.st_uid == os.getuid()
            and not root.st_mode & (0o077 if private else 0o027)
        )
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def regular(path, private):
    try:
        meta = path.lstat()
    except FileNotFoundError:
        return False
    require(
        stat.S_ISREG(meta.st_mode)
        and meta.st_uid == os.getuid()
        and meta.st_nlink == 1
        and meta.st_size < 8192
        and not meta.st_mode & (0o077 if private else 0o027)
    )
    return True


def publish(path, fd, data, private):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data.encode())
            f.flush()
            if not private and os.fstat(fd).st_mode & stat.S_ISGID:
                os.fchmod(f.fileno(), 0o640)
            os.fsync(f.fileno())
            os.replace(tmp, path)
            os.fsync(fd)
        finally:
            tmp.unlink(missing_ok=True)


def metric_text(record, ok):
    lines = [
        f"kubio_history_success {int(ok)}",
        f"kubio_history_last_success_seconds {record['success'] / 1000:.3f}",
    ]
    for k in KEYS:
        group = "entries" if k in KINDS else "gaps"
        lines.append(f'kubio_history_{group}_total{{kind="{k}"}} {record["counts"][k]}')
        lines.append(
            f'kubio_history_{group}_observed_seconds{{kind="{k}"}} {record["observed"][k] / 1000:.3f}'
        )
    return "\n".join(lines) + "\n"


def validate(record):
    parse(record["cursor"])
    require(integer(record["success"]))
    for field in ["counts", "observed"]:
        require(
            set(record[field]) == set(KEYS)
            and all(integer(v) for v in record[field].values())
        )


def write(state, directory, config, kubio, init=False):
    with locked(state, True) as private, locked(directory, False) as public:
        journal = state / STATE
        output = directory / OUTPUT
        existing = regular(output, False)
        current = pending = None
        if regular(journal, True):
            data = json.loads(journal.read_bytes())
            current, pending = data["current"], data["pending"]
            require(data["version"] == 1 and (current or pending))
            for row in (current, pending):
                if row is not None:
                    validate(row)
        # Never silently reinitialize after losing the owner's cursor.
        require(not init if current else init or pending)
        if not current and not pending:
            require(not existing)

        def save(record, queued):
            payload = {"version": 1, "current": record, "pending": queued}
            publish(journal, private, json.dumps(payload) + "\n", True)

        def finish(record):
            # Journal the timestamps too, so retrying just the final commit
            # cannot keep an already-published entry firing indefinitely.
            now = time.time_ns() // 1_000_000
            for key in KEYS:
                if current and current["counts"][key] < record["counts"][key]:
                    record["observed"][key] = now
            save(current, record)
            publish(output, public, metric_text(record, True), False)
            save(record, None)

        if pending:
            if existing and output.read_bytes() == metric_text(pending, True).encode():
                os.fsync(public)
                save(pending, None)
            else:
                finish(pending)
            current = pending
        try:
            next_page = fetch(current, config, kubio)
        except (ValueError, OSError, TypeError, KeyError, subprocess.SubprocessError):
            if current:
                publish(output, public, metric_text(current, False), False)
            return False
        validate(next_page)
        # Prepare -> publish -> commit. A failed commit is replayable under
        # the same directory lock. No event contents enter the journal.
        finish(next_page)
        return True


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--kubio", required=True, type=Path)
    p.add_argument("-c", required=True, type=Path)
    p.add_argument("--state", required=True, type=Path)
    p.add_argument("--directory", required=True, type=Path)
    p.add_argument(
        "--init", action="store_true", help="initialize once at the current tail"
    )
    args = p.parse_args()
    try:
        ok = write(args.state, args.directory, args.c, args.kubio, args.init)
    except (OSError, ValueError, TypeError, KeyError):
        ok = False
    if not ok:
        sys.exit(
            "History collection failed. Check socket, private state and publication permissions."
        )
