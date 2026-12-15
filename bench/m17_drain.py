"""Paired diagnostic of externally observable resources, with the M16 barriers.

The origin does not respond until all 128 transfers have arrived. Between
bursts it keeps the surviving sockets open and counts their next use. Only
inbound permit counts are exposed by Kubio's status command.
"""
import asyncio
from pathlib import Path
import time

from experiment import digest
from m8 import PROXY
from m8_report import require
from m8_server import HOST, IP, ports, process
from m12 import status
from m16_drain import until
from m16_gate import config
from run import DATA, sha


WIDTH, IDLE, ROUNDS = 128, 32, 24
WAIT_MS = 250


def plan(a, b):
    return dict(binaries=dict(A=digest(a), B=digest(b)), script=digest(Path(__file__)),
                width=WIDTH, max_idle=IDLE, rounds=ROUNDS, warmup_rounds=1,
                body_sha256=sha(DATA), idle_ms=WAIT_MS, after_close_ms=WAIT_MS,
                setup_s=1, warmup_s=1, rounds_s=4, waits_s=1, cleanup_s=2, total_s=9)


def memory(pid):
    root = Path(f'/proc/{pid}')
    fields = (line.split() for line in (root/'smaps_rollup').read_text().splitlines()
              if line.startswith(('Pss:', 'Pss_', 'Private_Dirty:')))
    return dict(kib={k.rstrip(':'): int(v) for k, v, *_ in fields},
                fds=len(list((root/'fd').iterdir())))


async def trial(folder, binary, port, result):
    peers = set()
    batch = {}
    accepted = requests = reused = 0
    errors = result['errors'] = []
    start = time.monotonic()

    async def origin(reader, writer):
        nonlocal accepted, requests, reused
        accepted += 1
        peers.add(writer)
        seen = False
        try:
            while line := await reader.readline():
                require(line == b'GET /api HTTP/1.1\r\n', 'origin protocol')
                await reader.readuntil(b'\r\n\r\n')
                require(writer not in batch, 'pipelining at barrier')
                # Preserve arrival order, as in the M16 origin fixture.
                batch[writer] = None
                requests += 1
                reused += int(seen)
                seen = True
        except Exception as exc:
            errors.append(repr(exc))
        finally:
            writer.close()
            peers.remove(writer)

    async def call():
        reader, writer = await asyncio.open_connection(IP, port)
        try:
            writer.write(f'GET /api HTTP/1.1\r\nHost: {HOST}\r\n\r\n'.encode())
            await writer.drain()
            headers = await reader.readuntil(b'\r\n\r\n')
            require(headers.startswith(b'HTTP/1.1 200 ') and
                    await reader.readexactly(len(DATA)) == DATA, 'client response')
        finally:
            writer.close()

    folder.mkdir(parents=True)
    async with await asyncio.start_server(origin, IP, 0, backlog=512) as server:
        cfg = folder/'kubio.toml'
        upstream = server.sockets[0].getsockname()[1]
        cfg.write_text(config(port, upstream))
        result.update(port=port, origin_port=upstream, config=cfg.read_text(), rounds=[])
        control = folder/'.kubio/kubio.toml.sock'
        with process([binary.resolve(), 'run', '-c', cfg.resolve()], folder, PROXY, False) as proc:
            await until(control.is_socket)
            result.update(pid=proc.pid, sha256=digest(Path(f'/proc/{proc.pid}/exe')))

            async def point(n):
                while True:
                    s = status(folder)
                    if s['active_requests'] == s['connections'] == n:
                        break
                    await asyncio.sleep(.002)
                active = len(batch)
                return dict(t_s=time.monotonic()-start, status=s,
                            inbound_permits=s['active_requests'], upstream_permits=None,
                            buffer_capacity_bytes=None, origin_active=active,
                            origin_idle=len(peers)-active, accepts=accepted,
                            calls=requests, reused=reused, **memory(proc.pid))

            result['start'] = await point(0)
            for i in range(ROUNDS+1):
                row = {}
                if i:
                    result['rounds'].append(row)
                else:
                    result['warmup'] = row
                pending = asyncio.gather(*(call() for _ in range(WIDTH)))
                try:
                    await until(lambda: len(batch) == WIDTH or errors or pending.done())
                    require(len(batch) == WIDTH and not errors, 'incomplete barrier')
                    row['full'] = await point(WIDTH)
                    for writer in batch:
                        writer.write(f'HTTP/1.1 200 OK\r\nContent-Length: {len(DATA)}\r\n\r\n'.encode()+DATA)
                    row['verified'] = len(await pending)
                finally:
                    if not pending.done():
                        pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                batch.clear()
                await until(lambda: len(peers) <= IDLE)
                row['idle'] = await point(0)
            await asyncio.sleep(WAIT_MS/1000)
            result['quiescent'] = await point(0)
            for peer in list(peers):
                peer.close()
            await until(lambda: not peers)
            await asyncio.sleep(WAIT_MS/1000)
            result['end'] = await point(0)
        result.update(exit_code=proc.returncode, control_removed=not control.exists())


def check(root: Path, a: Path, b: Path, evidence=None):
    start = time.monotonic()
    data = {} if evidence is None else evidence
    data['plan'] = plan(a, b)

    async def exercise():
        for arm, binary, port in zip('AB', (a, b), ports(2), strict=True):
            data[arm] = {}
            await trial(root/('drain-'+arm), binary, port, data[arm])

    try:
        asyncio.run(asyncio.wait_for(exercise(), timeout=7))
    finally:
        data['elapsed_s'] = time.monotonic()-start
    return data


def validate(data):
    p = data['plan']
    require(0 < data['elapsed_s'] <= 9 and p['rounds'] == ROUNDS and p['width'] == WIDTH
            and p['max_idle'] == IDLE and p['warmup_rounds'] == 1 and p['body_sha256'] == sha(DATA)
            and p['idle_ms'] == p['after_close_ms'] == WAIT_MS, 'drain plan')
    require(data['A']['pid'] != data['B']['pid'], 'reused process')
    for arm in 'AB':
        v = data[arm]
        require(v['sha256'] == p['binaries'][arm] and len(v['sha256']) == 64
                and v['config'] == config(v['port'], v['origin_port']), 'different product or limits')
        require(v['exit_code'] == 0 and v['control_removed'] and not v['errors'], 'drain shutdown')
        require(len(v['rounds']) == ROUNDS, 'incomplete drain trial')
        previous = None

        def verify(point, count, active, idle, wait_ms=0):
            nonlocal previous
            state = point['status']
            complete = count-active
            require(state['requests_total'] == point['calls'] == count
                    and state['2xx'] == complete and state['bytes_total'] == complete*len(DATA)
                    and state['aborted'] == state['rejected_total'] == 0, 'request ledger')
            require(point['inbound_permits'] == state['connections'] == state['active_requests']
                    == point['origin_active'] == active and point['origin_idle'] == idle,
                    'outstanding resources')
            require(point['upstream_permits'] is None and point['buffer_capacity_bytes'] is None,
                    'internal state unavailable on this binary')
            require(point['reused'] == max(0, count//WIDTH-1)*IDLE
                    and point['accepts'] >= count-point['reused'], 'origin reuse')
            require(abs(point['fds']-v['start']['fds']-active*2-idle) <= 1, 'residual descriptors')
            require(all(point['kib'][k] >= 0 for k in ('Pss', 'Pss_Anon', 'Pss_File', 'Private_Dirty'))
                    and point['kib']['Pss'] > 0, 'memory sample')
            if previous:
                require(previous['accepts'] <= point['accepts'] and
                        point['t_s']-previous['t_s'] >= wait_ms/1000, 'drain timeline')
            previous = point

        verify(v['start'], 0, 0, 0)
        for i, row in enumerate([v['warmup'], *v['rounds']], 1):
            require(row['verified'] == WIDTH, 'incomplete response')
            verify(row['full'], i*WIDTH, WIDTH, 0)
            verify(row['idle'], i*WIDTH, 0, IDLE)
        verify(v['quiescent'], (1+ROUNDS)*WIDTH, 0, IDLE, WAIT_MS)
        verify(v['end'], (1+ROUNDS)*WIDTH, 0, 0, WAIT_MS)
    return True


def summary(data):
    validate(data)
    report = {}
    for arm in 'AB':
        r = data[arm]
        samples = dict(start=r['start'], warmup=r['warmup']['idle'])
        samples.update({str(i): r['rounds'][i-1]['idle'] for i in (6, 12, 18, 24)})
        samples.update(quiescent=r['quiescent'], end=r['end'])
        growth = {}
        for key in ('Pss', 'Pss_Anon', 'Pss_File', 'Private_Dirty'):
            x = {k: v['kib'][key] for k, v in samples.items()}
            growth[key] = dict(after_24_minus_start=x['24']-x['start'],
                               after_24_minus_12=x['24']-x['12'],
                               released_last_round=r['rounds'][-1]['full']['kib'][key]-x['24'],
                               released_during_idle=x['24']-x['quiescent'],
                               released_on_close=x['quiescent']-x['end'],
                               end_minus_start=x['end']-x['start'])
        report[arm] = dict(samples=samples, changes_kib=growth)
    return report
