"""Bounded L1 check for idle upstream sockets after complete downstream drain."""
import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from experiment import digest
from m8 import PROXY, work
from m8_report import require
from m8_server import HOST, IP, ports, process
from m12 import status
from m16_gate import config
from run import DATA


def memory(pid):
    root = Path(f'/proc/{pid}')
    stats = {k.rstrip(':'): int(v) for k, v, *_ in
             (line.split() for line in (root/'smaps_rollup').read_text().splitlines()
              if line.startswith(('Pss:', 'Pss_')))}
    return dict(fds=len(list((root/'fd').iterdir())), kib=stats)


async def until(predicate):
    while not predicate():
        await asyncio.sleep(.002)


async def trial(folder, binary, port, result, rounds):
    peers = set()
    batch = []
    errors = result['errors'] = []

    async def origin(reader, writer):
        peers.add(writer)
        try:
            while line := await reader.readline():
                require(line == b'GET /api HTTP/1.1\r\n', 'origin request')
                await reader.readuntil(b'\r\n\r\n')
                batch.append(writer)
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
                    await reader.readexactly(len(DATA)) == DATA, 'client reply')
        finally:
            writer.close()

    folder.mkdir()
    async with await asyncio.start_server(origin, IP, 0, backlog=512) as server:
        cfg = folder/'kubio.toml'
        cfg.write_text(config(port, server.sockets[0].getsockname()[1]))
        result.update(config=cfg.read_text(), rounds=[])
        control = folder/'.kubio/kubio.toml.sock'
        with process([binary, 'run', '-c', cfg], folder, PROXY, False) as proc:
            await until(control.is_socket)

            async def point(n):
                while True:
                    s = status(folder)
                    if s['active_requests'] == s['connections'] == n:
                        return dict(held_by_origin=len(peers), status=s, **memory(proc.pid))
                    await asyncio.sleep(.002)

            result['start'] = await point(0)
            for _ in range(rounds):
                batch.clear()
                pending = asyncio.gather(*(call() for _ in range(128)))
                await until(lambda: len(batch) == 128)
                row = dict(full=await point(128))
                result['rounds'].append(row)
                for writer in batch:
                    writer.write(f'HTTP/1.1 200 OK\r\nContent-Length: {len(DATA)}\r\n\r\n'.encode()+DATA)
                await pending
                await until(lambda: len(peers) <= 32)
                row['idle'] = await point(0)
            for peer in list(peers):
                peer.close()
            await until(lambda: not peers)
            await asyncio.sleep(.03)
            result['end'] = await point(0)
        result.update(exit_code=proc.returncode, control_removed=not control.exists())


def validate(data):
    for arm in 'AB':
        r = data[arm]
        base = r['start']['fds']
        require(r['exit_code'] == 0 and r['control_removed'] and not r['errors'], 'shutdown')
        require(len(r['rounds']) == data['plan']['rounds'], 'drain coverage')
        for i, row in enumerate(r['rounds'], 1):
            for key, n in [('full', 128), ('idle', 0)]:
                p = row[key]
                s = p['status']
                require(s['active_requests'] == s['connections'] == n and
                        s['2xx'] == i*128-n and s['requests_total'] == i*128 and
                        p['held_by_origin'] == (128 if n else 32), 'occupancy')
                require(abs(p['fds']-base-n-p['held_by_origin']) <= 1, 'extra open descriptors')
        require(r['end']['fds'] <= base+1 and r['end']['held_by_origin'] == 0 and
                r['end']['status']['active_requests'] == r['end']['status']['connections'] == 0,
                'final drain')
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--retention', action='store_true', help='inspect anonymous PSS after warmup')
    args = parser.parse_args()
    root = work()
    bins = {a: root/(a+'16') for a in 'AB'}
    plan = dict(binaries={a:digest(b) for a,b in bins.items()}, script=digest(Path(__file__)),
                rounds=24 if args.retention else 4, width=128, setup_and_barriers_s=6, cleanup_s=3, total_s=9)
    dry = args.output.with_name('retention-plan.json' if args.retention else 'drain-plan.json')
    if args.dry_run:
        with dry.open('x') as f:
            print(json.dumps(plan, indent=2), file=f)
        print(plan)
        return
    require(plan == json.loads(dry.read_text()), 'drain plan mismatch')
    begin = time.monotonic()
    data = dict(plan=plan)
    with args.output.open('x') as f:
        try:
            with TemporaryDirectory(dir=root) as directory:
                for (arm,binary),port in zip(bins.items(), ports(2), strict=True):
                    data[arm] = {}
                    asyncio.run(asyncio.wait_for(trial(Path(directory)/arm, binary, port, data[arm], plan['rounds']), 3))
            data['passed'] = validate(data)
        finally:
            data['seconds'] = time.monotonic()-begin
            print(json.dumps(data, indent=2), file=f)


if __name__ == '__main__':
    main()
