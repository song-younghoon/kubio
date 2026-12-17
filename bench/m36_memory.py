"""M36 read-only Linux samples. Do not persist addresses or local paths."""

import hashlib
import os
import re
from pathlib import Path
from time import monotonic_ns

KEYS = {
    "Rss": "rss",
    "Pss": "pss",
    "Pss_Anon": "anon",
    "Pss_File": "file",
    "Pss_Shmem": "shmem",
    "Private_Clean": "clean",
    "Private_Dirty": "dirty",
}
MAPS = ("code", "ro", "rw", "libraries", "heap", "stack", "anonymous", "unknown")


def breakdown(proc):
    # Mapping labels describe ranges, including COW pages. The independent
    # rollup classifies physical pages. Never add values across these views.
    exe = os.stat(proc / "exe")
    data = dict.fromkeys(MAPS, 0)
    group = None
    with (proc / "smaps").open(errors="replace") as src:
        for line in src:
            if line.startswith("Pss:"):
                data[group] += int(line.split()[1])
            elif re.match(r"^[0-9a-f]+-", line):
                fields = line.rstrip().split(maxsplit=5)
                _, perm, _, dev, ino, *name = fields
                path = name[0] if name else ""
                if (
                    int(ino) == exe.st_ino
                    and os.makedev(*[int(x, 16) for x in dev.split(":")]) == exe.st_dev
                ):
                    group = "code" if "x" in perm else "rw" if "w" in perm else "ro"
                elif path in ("[heap]", "[stack]"):
                    group = path[1:-1]
                elif not path or path.startswith("[anon:"):
                    group = "anonymous"
                elif path.startswith("/") and ".so" in path.split("/")[-1]:
                    group = "libraries"
                else:
                    group = "unknown"
    return data


def accounting(proc):
    raw = (proc / "cgroup").read_bytes()
    path = Path(raw.decode().strip().removeprefix("0::/"))
    if not raw.startswith(b"0::/") or path.is_absolute() or ".." in path.parts:
        raise ValueError("cgroup v2 required")
    root = Path("/sys/fs/cgroup") / path

    def read(key):
        try:
            return (root / ("memory." + key)).read_text().strip()
        except (FileNotFoundError, PermissionError):
            return None

    stats = dict(x.split() for x in (read("stat") or "").splitlines())
    vals = {k: read(k) for k in ("current", "peak")}
    vals.update({k: stats.get(k) for k in ("anon", "file", "sock")})
    return hashlib.sha256(raw).hexdigest(), {
        k: int(v) if v is not None else None for k, v in vals.items()
    }


def snapshot(pid, phase, *, maps=False):
    proc = Path("/proc") / str(pid)

    def start():
        return int((proc / "stat").read_text().rsplit(")", 1)[1].split()[19])

    identity = start()
    now = monotonic_ns()
    metrics = {}
    for s in (proc / "smaps_rollup").read_text().splitlines()[1:]:
        k, n, unit = s.split()
        if k[:-1] in KEYS:
            if unit != "kB":
                raise ValueError("unexpected unit")
            metrics[KEYS[k[:-1]]] = int(n)
    scope, cgroup = accounting(proc)
    r = {
        "t_ns": now,
        "pid": pid,
        "start": identity,
        "phase": phase,
        "unit": "KiB",
        "cgroup_unit": "bytes",
        "scope": scope,
        "cgroup": cgroup,
        "fd": len(os.listdir(proc / "fd")),
        "threads": len(os.listdir(proc / "task")),
        **{k: metrics.get(k) for k in KEYS.values()},
    }
    if maps:
        r["maps"] = breakdown(proc)
    if start() != identity:
        raise ValueError("process replaced")
    r["end_ns"] = monotonic_ns()
    validate(r)
    return r


def validate(row):
    if row["unit"] != "KiB" or row["cgroup_unit"] != "bytes" or not row["phase"]:
        raise ValueError("phase or unit")
    if not 0 < row["t_ns"] <= row["end_ns"] or not re.fullmatch(
        "[a-f0-9]{64}", row["scope"]
    ):
        raise ValueError("clock or cgroup")
    if any(
        type(row[k]) is not int or row[k] <= 0
        for k in ("pid", "start", "rss", "pss", "threads", "fd")
    ):
        raise ValueError("required process sample")
    if not row["pss"] <= row["rss"]:
        raise ValueError("PSS outside resident set")
    parts = [row[k] for k in ("anon", "file", "shmem")]
    if None not in parts and not 0 <= row["pss"] - sum(parts) <= 2:
        raise ValueError("components outside rounding bounds")
    if (
        row["clean"] is not None
        and row["dirty"] is not None
        and row["clean"] + row["dirty"] > row["pss"]
    ):
        raise ValueError("private pages")
    if set(row["cgroup"]) != {"current", "peak", "anon", "file", "sock"}:
        raise ValueError("incomplete scope")
    if "maps" in row and set(row["maps"]) != set(MAPS):
        raise ValueError("mapping classes")
    for v in [
        *parts,
        row["clean"],
        row["dirty"],
        *row["cgroup"].values(),
        *row.get("maps", {}).values(),
    ]:
        if v is not None and (type(v) is not int or v < 0):
            raise ValueError("invalid measurement")
