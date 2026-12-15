"""L1 admission and cleanup on the uninstrumented product, using the M14 origin.

The public active_requests counter belongs to the inbound request budget. To
test the distinct upstream budget, hold every admitted exchange at the origin,
then fill all 128 slots again in the same process after downstream cancellation.
"""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import time

from experiment import digest
from m8 import PROXY
from m8_report import require
from m8_server import HOST, IP, ports, process
from m12 import status
from m12_lifecycle import PREFIX
from m14_gate import Gate, UNAVAILABLE
from run import DATA


def config(port, origin):
    return f'''[server]
http_listen = "{IP}:{port}"

[upstream.api]
targets = ["http://{IP}:{origin}"]
max_in_flight = 128
max_queue = 0
max_idle = 32
retries = 0

[[site]]
host = "{HOST}"
tls = "off"
[[site.route]]
path_prefix = "/api"
upstream = "api"
'''


async def finish(requests):
    # M14 Request.finish verifies the exact status, content length and body.
    codes = await asyncio.gather(*(r.finish() for r in requests))
    return codes.count(200)


async def boundary(folder, port, gate, row):
    start = gate.entries
    row['points'] = {}

    async def capture(label, active):
        until = time.monotonic() + .5
        while True:
            current = status(folder)
            if current['connections'] == current['active_requests'] == active:
                row['points'][label] = dict(entries=gate.entries-start, status=current)
                return
            require(time.monotonic() < until, 'outstanding requests at '+label)
            await asyncio.sleep(.002)

    await capture('initial', 0)
    pending = await gate.batch([port]*127)
    await capture('at127', 127)
    last = await gate.enter(port)
    # Only the first frame of one response is available. Its lease must count
    # alongside the 127 outstanding requests still waiting for origin headers.
    await pending[1].prefix()
    await capture('at128', 128)
    row['response129'] = await gate.reject(port)
    await capture('refused', 128)
    row['response128'] = await last.finish()
    await capture('released', 127)
    pending.append(await gate.enter(port))
    await capture('refilled', 128)
    for stage in ('before_headers', 'during_body'):
        request = pending.pop(0)
        request.abort()
        await capture(stage, 127)
        # Withhold the origin response (or the remaining bytes) until a
        # different exchange has actually reached the origin.
        pending.append(await gate.enter(port))
        await capture(stage+'_refill', 128)
        request.peer().close()
    row['finished'] = await finish(pending)
    await capture('drained', 0)

    # A leak of even one admission prevents this second barrier.
    fresh = await gate.batch([port]*128)
    await capture('fresh128', 128)
    row['fresh129'] = await gate.reject(port)
    row['fresh_finished'] = await finish(fresh)
    await capture('empty', 0)


@asynccontextmanager
async def origin_server(gate):
    async with await asyncio.start_server(gate.accept, IP, 0, backlog=512) as server:
        try:
            yield server.sockets[0].getsockname()[1]
        finally:
            # A broken candidate may leave a barrier incomplete. Close all
            # retained origin sockets before asyncio waits for disconnection.
            server.close()
            if hasattr(server, 'close_clients'):
                server.close_clients()
            for fut in gate.channels.values():
                if fut.done() and not fut.cancelled():
                    fut.result()[1].close()


async def exercise(root, a, b, result):
    gate = Gate()
    async with origin_server(gate) as origin:
        result.update(origin=origin, origin_errors=gate.errors, trials={})
        direct = await gate.batch([origin]*129)
        result['direct_held'] = gate.entries
        result['direct_ok'] = await finish(direct)
        for arm, binary, port in zip('AB', (a, b), ports(2), strict=True):
            folder = root/('admission-'+arm)
            folder.mkdir(parents=True)
            cfg = folder/'kubio.toml'
            cfg.write_text(config(port, origin))
            control = folder/'.kubio/kubio.toml.sock'
            row = result['trials'][arm] = dict(port=port, sha256=digest(binary), config=cfg.read_text())
            with process([binary.resolve(), 'run', '-c', cfg.resolve()], folder, PROXY, False) as proc:
                deadline = time.monotonic()+.6
                while not control.is_socket():
                    require(proc.poll() is None and time.monotonic() < deadline, 'gate startup')
                    await asyncio.sleep(.002)
                await boundary(folder, port, gate, row)
            row.update(exit_code=proc.returncode, control_removed=not control.exists())
        result.update(origin_entries=gate.entries, attempts=len(gate.channels))


def check(root: Path, a: Path, b: Path, evidence=None) -> dict:
    """Save the result before calling validate() separately."""
    start = time.monotonic()
    result = {} if evidence is None else evidence
    try:
        asyncio.run(asyncio.wait_for(exercise(root, a, b, result), timeout=2.5))
    finally:
        result['elapsed_s'] = time.monotonic()-start
    return result


# Expected origin admissions, active requests, 2xx headers, 503s and pre-header
# aborts. The mid-body abort has already emitted 200, so is only counted in 2xx.
POINTS = {
    'initial': (0, 0, 0, 0, 0),
    'at127': (127, 127, 0, 0, 0),
    'at128': (128, 128, 1, 0, 0),
    'refused': (128, 128, 1, 1, 0),
    'released': (128, 127, 2, 1, 0),
    'refilled': (129, 128, 2, 1, 0),
    'before_headers': (129, 127, 2, 1, 1),
    'before_headers_refill': (130, 128, 2, 1, 1),
    'during_body': (130, 127, 2, 1, 1),
    'during_body_refill': (131, 128, 2, 1, 1),
    'drained': (131, 0, 130, 1, 1),
    'fresh128': (259, 128, 130, 1, 1),
    'empty': (259, 0, 258, 2, 1),
}


def validate(result):
    require(result['direct_held']==result['direct_ok']==129 and not result['origin_errors']
            and result['origin_entries']==129+2*259 and result['attempts']==129+2*261,
            'direct origin capacity, retry or admission mismatch')
    require(set(result['trials'])=={'A','B'}, 'gate coverage')
    for row in result['trials'].values():
        require(row['config']==config(row['port'],result['origin']) and row['exit_code']==0
                and row['control_removed'] and len(row['sha256'])==64, 'gate config or shutdown')
        require(row['response128']==200 and row['response129']==row['fresh129']==503
                and row['finished']==row['fresh_finished']==128, 'gate response')
        require(set(row['points'])==set(POINTS), 'missing barrier')
        for label,(entries,active,ok,refused,aborted) in POINTS.items():
            point = row['points'][label]
            s = point['status']
            require(point['entries']==entries and s['connections']==s['active_requests']==active
                    and s['requests_total']==entries+refused and s['2xx']==ok
                    and s['5xx']==refused and s['aborted']==aborted and s['rejected_total']==0
                    and s['healthy_targets']==1, 'gate ledger '+label)
            if not active:
                prefix = len(PREFIX) if ok else 0
                expected = max(0,ok-1)*len(DATA) + prefix + refused*len(UNAVAILABLE)
                require(s['bytes_total']==expected, 'gate bytes '+label)
    return True
