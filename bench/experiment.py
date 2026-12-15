"""Common M7 provenance, local exclusion and crash-safe sample checkpoints."""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import resource
import signal
import ssl
import subprocess
import tempfile


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def environment(bins, cpus, sources):
    root = Path(__file__).resolve().parents[1]

    def read(*cmd):
        return subprocess.check_output(cmd, text=True, cwd=root).strip()

    cgroup = Path('/sys/fs/cgroup') / Path('/proc/self/cgroup').read_text().strip().split(':')[-1].lstrip('/')
    return dict(
        platform=platform.platform(), cpu=next(line.split(':', 1)[1].strip() for line in
            Path('/proc/cpuinfo').read_text().splitlines() if line.startswith('model name')),
        affinity=cpus, fd_limit=list(resource.getrlimit(resource.RLIMIT_NOFILE)),
        go=read('go', 'version'), rust=read('rustc', '--version'), caddy=read(bins['caddy'], 'version'),
        python=platform.python_version(), openssl=ssl.OPENSSL_VERSION,
        git=read('git', 'rev-parse', 'HEAD'), dirty=bool(read('git', 'status', '--porcelain')),
        production_dirty=bool(read('git', 'status', '--porcelain', '--', 'Cargo.*', 'src')),
        production_sha256=hashlib.sha256(b''.join(
            p.read_bytes() for p in [root/'Cargo.toml', root/'Cargo.lock', *sorted((root/'src').rglob('*.rs'))]
        )).hexdigest(),
        mem_total_kib=int(Path('/proc/meminfo').read_text().split()[1]),
        cgroup_limits={p.name: p.read_text().strip() for p in
                       [cgroup/'cpu.max', cgroup/'memory.max'] if p.exists()},
        executable={k: dict(bytes=v.stat().st_size, sha256=digest(v)) for k,v in bins.items()},
        inputs={Path(p).name:digest(p) for p in sources})


@contextmanager
def exclusive():
    # One experiment on this host. Keep the lock inode across successive runs.
    if not __debug__:
        raise RuntimeError('benchmark requires Python assertions')
    with (Path(os.environ['TMPDIR']) / f'kubio-bench-{os.getuid()}.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = signal.signal(signal.SIGTERM, signal.getsignal(signal.SIGINT))
        try:
            yield
        finally:
            signal.signal(signal.SIGTERM, previous)


def checkpoint(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False) as f:
        try:
            json.dump(data, f, indent=2, allow_nan=False)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def restore(path, expected, resume):
    if not resume:
        if path.exists():
            raise FileExistsError(f'{path} exists, use --resume or a new output')
        return dict(expected, started_utc=stamp(), rows=[])
    data = json.loads(path.read_text())
    for k, v in expected.items():
        if data.get(k) != v:
            raise ValueError(f'cannot resume with different {k}')
    return data


def passed(row, planned):
    # Timeouts are a subset of errors. Avoid rounding at exactly 0.1%.
    return bool(row['ok'] and row['p99_ms'] <= 10 and
                (row['errors'] + row['missed']) * 1000 <= planned)
