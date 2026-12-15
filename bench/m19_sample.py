"""M19 launch and measure a single fresh scoring or direct-origin window.

Keep the archived M17 driver intact. The FIFO, snapshots and resource window
below follow m17.measure, which fixes both warmup and the set of payloads.
"""
import json
import os
from pathlib import Path
import time

from experiment import passed
from m8 import work
from m8_report import require
from m8_server import process
from m10_resources import Monitor
from m11 import observed
from m11_cpu import ticks, usage
from m12 import snapshots
from m13 import throttling
from m13_server import statuses
from m14 import origin_for
from m17 import delta, observe_origin, server


def command(driver, targets, cfg, case):
    warm, duration, cases = {
        'screen': (1, 2, ('screen',)),
        'primary': (1, 3, ('closed', 'wide')),
        'follow': (0.5, 2, ('closed', 'h2x1', 'h2x4', 'rate')),
    }[cfg['phase']]
    require((cfg['warmup'], cfg['duration']) == (warm, duration) and case in cases,
            'unexpected M19 load window')
    rate = 12000 if case == 'rate' else 0
    width = {'wide': 128, 'screen': 48}.get(case, 32)
    cmd = [driver, '-ports', ','.join(map(str, targets)), '-warmup', f'{warm}s',
           '-duration', f'{duration}s', '-rate', str(rate), '-concurrency', str(width)]
    if case.startswith('h2'):
        cmd.extend(['-ca', work()/'m8-certs/ca.pem', '-h2-conns', case[-1]])
    elif case == 'screen':
        cmd.append('-screen')
    elif case == 'closed' and cfg['phase'] == 'follow':
        cmd.append('-medium')
    return cmd, rate


def measure(folder, row, cfg, driver, group, backend, origin, layout):
    cmd, rate = command(driver, row['targets'], cfg, row['job']['case'])
    row['driver_command'] = list(map(str, cmd))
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
        row['client_info'] = observed(client.pid, layout['client'])
        require(Path(f'/proc/{client.pid}/exe').resolve() == driver, 'wrong client')
        row['warmup_origin'] = delta(initial, observe_origin(row, origin, 'warm'))
        snapshots(row, group, origin, 'before')
        roles = dict(servers=[c.proc.pid for c in group] or [backend.pid],
                     client=[client.pid], origin=[backend.pid] if group else [])
        monitor = Monitor(roles, client)
        try:
            monitor.start()
            before = observe_origin(row, origin, 'before')
            first = ticks(layout['allowed'])
            row['throttle_before'] = throttling(group)
            monitor.begin()
            sent = time.monotonic_ns()
            signals.write(b'go\n')
            time.sleep(cfg['duration']/2)
            row['during'] = statuses(row['instances'])
            mid = time.monotonic_ns()
            done = receive('done')
            received = time.monotonic_ns()
            monitor.end()
            row['throttle_after'] = throttling(group)
            last = ticks(layout['allowed'])
            row['window_ns'] = dict(elapsed=done['elapsed_ns'], external=received-sent,
                                    sent=sent, mid=mid, received=received)
            row['host'] = dict(first=first, last=last, busy_pct=usage(first, last))
            row['metrics'] = m = receive('result')
            row['resources'] = resources = monitor.finish()
        finally:
            monitor.close()
        row['upstream'] = delta(before, observe_origin(row, origin, 'after'))
        snapshots(row, group, origin, 'after')
        signals.write(b'stop\n')
        require(client.wait(timeout=2) == 0, 'client exit')
    cpu = sum(s['user_s']+s['system_s'] for s in resources['servers'])
    row['cpu_us_per_ok'] = cpu*1e6/m['ok']
    row['cores'] = cpu/m['seconds']
    row['slo'] = passed(m, rate*cfg['duration']) if rate else None


def sample(folder, row, cfg, bins, layout, endpoints):
    with origin_for(folder, row, bins, layout) as (backend, origin):
        job = row['job']
        if job['variant'] == 'direct':
            row.update(binary='rust', instances=[], processes=[], targets=[origin]*2)
            measure(folder, row, cfg, bins['driver'], [], backend, origin, layout)
            return
        # m17.server adds /api/medium to exact HTTP exceptions only for its
        # primary closed case. M19 reserves this body exclusively for follow.
        fixture = 'primary' if cfg['phase'] == 'follow' else 'follow'
        row['job'] = dict(job, group=fixture)
        try:
            with server(folder, row, bins, layout, origin, endpoints) as group:
                measure(folder, row, cfg, bins['driver'], group, backend, origin, layout)
        finally:
            row['job'] = job
