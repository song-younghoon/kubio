"""Read Kubio's owner-only metrics socket and atomically publish a TLS snapshot."""

import argparse
import fcntl
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MAX = 4 * 1024 * 1024
SLOTS = 16
SITE = re.compile(
    r"kubio_certificate_(risk|identity|not_after_seconds|retry_at_seconds|retry_margin_seconds)"
    r'\{site="([0-9]+)",source="(manual|acme|local)"\} (-?[0-9]+)'
)
SLOT = re.compile(r"# assignment ([0-9]+) ([0-9]+) ([0-9]+)")
LAST = "kubio_collection_last_success_seconds"
COUNTERS = re.compile(
    r'kubio_certificate_(transitions_total\{risk="(warning|critical|normal|unavailable|preparing)"\}'
    r"|recoveries_total|event_drops_total|observer_lag_seconds) [0-9]+(?:\.[0-9]+)?"
)


def previous(path):
    if not path.exists():
        return {}, 0
    if not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_size > MAX * 2:
        raise ValueError("invalid output")
    slots = {}
    last = 0
    for line in path.read_text().splitlines():
        if m := SLOT.fullmatch(line):
            site, identity, turn = m.groups()
            slots[site] = int(identity), int(turn)
        elif line.startswith(LAST + " "):
            last = int(line.split()[1])
    return slots, last


def render(raw, previous_slots):
    # Do not expose arbitrary labels or copy diagnostic text from the socket.
    if not raw.endswith(b"\nkubio_certificate_snapshot_complete 1\n") or len(raw) > MAX:
        raise ValueError("incomplete or oversized metrics")
    lines = raw.decode().splitlines()
    if not {"kubio_live 1", "kubio_ready 1", "kubio_draining 0"}.issubset(lines):
        raise ValueError("server not ready")
    selected = []
    groups = {}
    for line in lines:
        if COUNTERS.fullmatch(line):
            selected.append(line)
        if m := SITE.fullmatch(line):
            field, site, source, value = m.groups()
            row = groups.setdefault((site, source), {})
            if field in row:
                raise ValueError("duplicate field")
            row[field] = int(value)
        elif line.startswith(("kubio_certificate_risk", "kubio_certificate_identity")):
            raise ValueError("unknown risk shape")
    if not any(s.startswith("kubio_certificate_event_drops_total ") for s in selected):
        raise ValueError("no M33 observer")
    slots = previous_slots.copy()
    if len({site for site, _ in groups}) != len(groups):
        raise ValueError("duplicate slot")
    for (site, source), data in sorted(groups.items()):
        identity = data["identity"]
        if not 0 < identity < 2**53 or data["risk"] not in range(5):
            raise ValueError("invalid risk or identity")
        former, turn = slots.get(site, (identity, 0))
        if former != identity:
            turn = (turn + 1) % SLOTS
        slots[site] = identity, turn
        labels = f'site="{site}",source="{source}",assignment="{turn}"'
        for field, value in data.items():
            if field != "identity":
                selected.append(f"kubio_certificate_{field}{{{labels}}} {value}")
    return slots, selected


def write(directory, config, kubio):
    root = directory.stat(follow_symlinks=False)
    if (
        not stat.S_ISDIR(root.st_mode)
        or root.st_uid != os.getuid()
        or root.st_mode & 0o027
    ):
        raise ValueError("unsafe directory")
    dest = directory / "kubio.prom"
    lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if dest.is_symlink():
            raise ValueError("refusing symlink")
        slots, last = previous(dest)
        # Never refresh a successful timestamp on any collection error.
        try:
            raw = subprocess.check_output(
                [kubio, "metrics", "-c", config],
                timeout=4,
                stderr=subprocess.DEVNULL,
            )
            slots, lines = render(raw, slots)
            last = int(time.time())
            success = 1
        except (subprocess.SubprocessError, ValueError, OSError, KeyError):
            lines = []
            success = 0
        lines.extend([f"kubio_collection_success {success}", f"{LAST} {last}"])
        for site, (identity, turn) in sorted(slots.items()):
            lines.append(f"# assignment {site} {identity} {turn}")
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
            tmp = Path(out.name)
            try:
                out.write(("\n".join(lines) + "\n").encode())
                # A setgid 2750 directory can grant a dedicated exporter read access.
                if root.st_mode & stat.S_ISGID:
                    os.fchmod(out.fileno(), 0o640)
                out.flush()
                os.fsync(out.fileno())
                os.replace(tmp, dest)
                os.fsync(lock)
            finally:
                tmp.unlink(missing_ok=True)
        return success
    finally:
        os.close(lock)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubio", required=True, type=Path)
    parser.add_argument("-c", required=True, type=Path)
    parser.add_argument("--directory", required=True, type=Path)
    args = parser.parse_args()
    try:
        ok = write(args.directory, args.c, args.kubio)
    except (OSError, ValueError):
        ok = False
    if not ok:
        sys.exit(
            "Kubio collection failed. Inspect the private socket and output directory."
        )
