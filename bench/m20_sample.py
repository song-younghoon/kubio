"""One fresh M20 loopback topology. No product rewrites or timing across trials."""
import json
import os
from pathlib import Path
import time

import products
from m8 import work
from m8_report import require
from m8_server import DATA, get, parity, ports, process, ready, secure, stats
from m10 import nginx_owners, server_config
from m10_resources import Monitor, _memory, _members, _scope
from m11 import observed
from m11_cpu import ticks, usage
from m14 import origin_for
from m17 import delta, observe_origin

NAMES = dict(K='kubio', C='caddy', N='nginx', T='traefik', P='kubio')
FD = 4096


def configure(arm, folder, http, https, origin, certs, exe):
    args = products.configure(NAMES[arm], folder, http, https, f'127.0.0.1:{origin}', certs)
    if arm in ('K', 'P'):
        cfg = folder / 'kubio.toml'
        cfg.write_text(server_config(cfg.read_text(), 'A').replace('"/api/big",', '"/api/big", "/api/medium",'))
    files = {p.name: p.read_text() for p in folder.iterdir()
             if p.suffix in ('.toml', '.conf') or p.name == 'Caddyfile'}
    return ['prlimit', f'--nofile={FD}:{FD}', '--', str(exe), *args[1:]], files


def normalized(files, folder, http, https, origin):
    def replace(text):
        text = text.replace(str(folder), '$DIR')
        for port, key in [(http, 'HTTP'), (https, 'TLS'), (origin, 'UP')]:
            text = text.replace(f':{port}', ':$'+key)
        return text
    return {k: replace(v) for k, v in files.items()}


def command(driver, target, cfg, case, certs):
    cmd = [str(driver), '-ports', f'{target},{target}', '-warmup', f"{cfg['warmup']:g}s",
           '-duration', f"{cfg['duration']:g}s", '-rate', '12000' if case == 'F' else '0',
           '-concurrency', '128' if case == 'W' else '32']
    if case in ('S', 'M', 'T'):
        cmd.extend(['-ca', str(certs/'ca.pem')])
        if case != 'T':
            cmd.extend(['-h2-conns', '1' if case == 'S' else '4'])
    if case == 'D':
        cmd.append('-medium')
    return cmd


def identity(pid, path):
    proc = Path('/proc')/str(pid)
    exe = (proc/'exe').resolve()
    require(exe == path and os.path.samefile(proc/'exe', path), 'wrong live executable')
    env = {key.decode(): value.decode() for entry in (proc/'environ').read_bytes().split(b'\0')
           for key, _, value in [entry.partition(b'=')] if key in (b'GOMAXPROCS', b'TOKIO_WORKER_THREADS')}
    return dict(pid=pid, path=str(exe), env=env)


def throttle(monitor):
    out = {}
    for role, pids in monitor.roles.items():
        for pid in pids:
            fields = dict(s.split() for s in (monitor.scopes[pid]/'cpu.stat').read_text().splitlines())
            out[role] = {k: int(fields[k]) for k in ('nr_throttled', 'throttled_usec') if k in fields}
    return out


def measure(folder, row, cfg, driver, proxy, backend, origin, layout):
    target = row['target']
    cmd = row['driver_command'] = command(driver, target, cfg, row['job']['case'], work()/'m8-certs')
    fifo = folder/'commands'
    os.mkfifo(fifo, mode=0o600)
    initial = observe_origin(row, origin, 'initial')
    with fifo.open('rb+', buffering=0) as signals, process(
            ['bash', '-c', 'exec "$@" < commands', 'driver', *cmd], folder, layout['client'], True) as client:
        def receive(event):
            line = client.stdout.readline()
            if not line:
                raise RuntimeError((folder/'server.log').read_text(errors='replace')[-1000:])
            payload = json.loads(line)
            require(payload['event'] == event, 'generator protocol')
            return payload

        row['warmup'] = receive('ready')
        row['client'] = dict(**identity(client.pid, driver), info=observed(client.pid, layout['client']))
        row['warmup_origin'] = delta(initial, observe_origin(row, origin, 'warm'))
        roles = dict(servers=[(proxy or backend).pid], client=[client.pid], origin=[backend.pid] if proxy else [])
        monitor = Monitor(roles, client)
        try:
            monitor.start()
            before = observe_origin(row, origin, 'before')
            first = ticks(layout['allowed'])
            row['throttle_before'] = throttle(monitor)
            monitor.begin()
            sent = time.monotonic_ns()
            signals.write(b'go\n')
            done = receive('done')
            received = time.monotonic_ns()
            monitor.end()
            row['throttle_after'] = throttle(monitor)
            last = ticks(layout['allowed'])
            row['window_ns'] = dict(elapsed=done['elapsed_ns'], external=received-sent, sent=sent, received=received)
            row['host'] = dict(first=first, last=last, busy_pct=usage(first, last))
            row['metrics'] = m = receive('result')
            row['resources'] = monitor.finish()
        finally:
            monitor.close()
        row['upstream'] = delta(before, observe_origin(row, origin, 'after'))
        if row['job']['arm'] == 'N':
            row['owners'] = nginx_owners(proxy.pid, target, {s['client_port'] for s in m['sockets']})
        signals.write(b'stop\n')
        require(client.wait(timeout=2) == 0, 'client exit')


def sample(folder, row, cfg, bins, meta):
    arm, case = row['job']['arm'], row['job']['case']
    layout = meta['layout']
    with origin_for(folder, row, bins, layout) as (backend, origin):
        row['origin'].update(identity(backend.pid, bins['rust']))
        if arm == 'direct':
            scope = _scope(backend.pid)
            row.update(target=origin, idle=_memory(scope, _members(scope)))
            measure(folder, row, cfg, bins['driver'], None, backend, origin, layout)
        else:
            http, https = ports(2)
            certs = work()/'m8-certs'
            cmd, files = configure(arm, folder, http, https, origin, certs, bins[arm])
            require(normalized(files, folder, http, https, origin) == meta['templates'][arm], 'config drift')
            row.update(http=http, https=https, command=cmd, files=files, folder=str(folder),
                       target=https if case in ('S', 'M', 'T') else http)
            with process(cmd, folder, layout['product'], True, nginx=arm == 'N') as proxy:
                ready(proxy, http)
                scope = _scope(proxy.pid)
                row.update(server=dict(**identity(proxy.pid, bins[arm]), info=observed(proxy.pid, layout['product'])),
                           idle=_memory(scope, _members(scope)))
                if cfg['phase'] == 'L1':
                    row['parity'] = parity(http, origin)
                    row['secure'] = secure(https, certs)
                    require(get(http, '/api?parity') == (200, DATA), 'header probe')
                    row['forward'] = stats(origin)
                measure(folder, row, cfg, bins['driver'], proxy, backend, origin, layout)
            row['exit'] = proxy.returncode
    pids = {p for g in ('servers', 'origin', 'client') for r in row['resources'][g] for p in r['members']}
    require(all(not Path(f'/proc/{pid}').exists() for pid in pids), 'surviving process')
    row['reaped'] = sorted(pids)
