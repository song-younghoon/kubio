"""M14 reuses M13's single-process launcher, start barrier and listener checks."""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import socket
import time

from experiment import digest
from m8_report import require
from m13_server import configure, listeners, prepared, spawn, statuses


def snapshot(child, reset=False):
    directory = os.open(child.cwd.parent/'s0'/'.kubio', os.O_RDONLY | os.O_DIRECTORY)
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(1)
            sock.connect(f'/proc/self/fd/{directory}/kubio.toml.sock')
            sock.sendall(b'reset-slots\n' if reset else b'slots\n')
            with sock.makefile() as reply:
                require(reply.readline() == 'OK\n', 'slot snapshot')
                return json.load(reply)
    finally:
        os.close(directory)


def binding(identity, arm, origin):
    n = 1 if arm == 'A' else 2
    require(identity['mode'] == ('A' if arm == 'A' else 'R1') and
            len(identity['sets']) == len(identity['runtimes']) == n and
            identity['admission'] == dict(arm=arm, origin=f'http://127.0.0.1:{origin}/',
                shared=arm == 'G', free_views=[64 if arm == 'L' else 128]*n, unique_free=128,
                runtimes=[r['id'] for r in identity['runtimes']]), 'scope, limit or permit leak')


@contextmanager
def serving(folder, row, binary, cpus, origin, endpoints, controlled=False):
    arm = row['job']['variant']
    require(arm in ('A','L','G'), 'unexpected server')
    if not controlled:
        endpoints = endpoints[:2]*2
    sets = row['instances'] = configure(folder, arm, endpoints, origin)
    for item in sets:
        conf = Path(item['path'])/'kubio.toml'
        text = item['config']
        if arm == 'G':
            require(text.count('max_in_flight = 64') == 1, 'local limit')
            text = text.replace('max_in_flight = 64','max_in_flight = 128')
        if controlled:
            require(text.count('header_timeout_ms = 30000') == 1, 'original header timeout')
            text = text.replace('header_timeout_ms = 30000','header_timeout_ms = 650')
        conf.write_text(text)
        item.update(config=text, sha256=digest(conf))
    with ExitStack() as stack:
        child = spawn(stack, folder, arm, sets, binary, cpus, 0)
        row['processes'] = [child.rec]
        prepared(child, binary, cpus)
        binding(child.rec['identity'], arm, origin)
        row['listening'] = listeners([child])
        row['start_ns'] = time.monotonic_ns()
        (child.cwd/'start').touch(exist_ok=False)
        row['initial'] = statuses(sets)
        yield [child]
        if child.proc.poll() is None:
            child.proc.terminate()
        child.rec['exit_code'] = child.proc.wait(timeout=2)
        require(child.rec['exit_code'] == 0, 'server exit')
        child.rec['final'] = json.loads((child.cwd/'identity-final.json').read_text())
        binding(child.rec['final'], arm, origin)
        for key in ('slots','diag'):
            path = child.cwd/(key+'.json')
            if binary.name == 'diag14':
                child.rec[key] = json.loads(path.read_text())
            else:
                require(not path.exists(), 'instrumentation active in scores')
    require(not any(folder.glob('s*/.kubio/*.sock')), 'control socket leak')
