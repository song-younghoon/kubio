"""L1 only. A real origin retains each exchange until the test sends a reply.

There is no concurrency semaphore in the fixture. Every successful admission
requires receipt of the matching request at the origin before the next step.
"""
import asyncio
from pathlib import Path
import socket
import struct
import time

from m8_report import require
from m8_server import HOST, IP, ports
from m12_lifecycle import PREFIX, TAIL, released
from run import DATA, sha


UNAVAILABLE = b'upstream unavailable'
ORIGIN_ERROR = b'origin injected 503'
REASONS = ('local_full', 'global_full', 'no_healthy', 'origin_503',
           'transport_502', 'header_timeout', 'inbound', 'other')


class Gate:
    def __init__(self):
        self.channels = {}
        self.entries = 0
        self.errors = []

    async def accept(self, reader, writer):
        try:
            head = await reader.readuntil(b'\r\n\r\n')
            verb, path, version = head.split(b'\r\n', 1)[0].split()
            require(verb == b'GET' and version == b'HTTP/1.1', 'origin protocol')
            future = self.channels[path.decode('ascii')]
            require(not future.done(), 'duplicate origin entry')
            self.entries += 1
            # Strong references to both ends keep the upstream socket open.
            future.set_result((reader, writer))
        except Exception as exc:
            self.errors.append(repr(exc))
            writer.close()

    async def send(self, port):
        path = f'/api?gate={len(self.channels)}'
        future = self.channels[path] = asyncio.get_running_loop().create_future()
        reader, writer = await asyncio.open_connection(IP, port)
        writer.write(f'GET {path} HTTP/1.1\r\nHost: {HOST}\r\n\r\n'.encode('ascii'))
        await writer.drain()
        return Request(reader, writer, future)

    async def enter(self, port):
        request = await self.send(port)
        await request.origin
        return request

    async def reject(self, port):
        request = await self.send(port)
        code = await request.read(503, UNAVAILABLE)
        require(not request.origin.done(), '503 unexpectedly entered origin')
        return code

    async def batch(self, destinations):
        return await asyncio.gather(*(self.enter(p) for p in destinations))


class Request:
    def __init__(self, reader, writer, origin):
        self.reader, self.writer, self.origin = reader, writer, origin

    def peer(self):
        return self.origin.result()[1]

    async def head(self, status, size):
        head = await self.reader.readuntil(b'\r\n\r\n')
        lines = head.lower().split(b'\r\n')
        require(lines[0].split()[:2] == [b'http/1.1', str(status).encode()],
                f'expected {status}, got {lines[0]!r}')
        require(f'content-length: {size}'.encode() in lines, 'bad response length')

    async def read(self, status, body):
        await self.head(status, len(body))
        require(await self.reader.readexactly(len(body)) == body, 'bad response')
        self.writer.close()
        return status

    def write(self, status, body, remaining=0):
        self.peer().write(f'HTTP/1.1 {status} Test\r\nConnection: close\r\n'
                          f'Content-Length: {len(body)+remaining}\r\n\r\n'.encode() + body)

    async def finish(self, status=200, body=DATA):
        self.write(status, body)
        self.peer().close()
        return await self.read(status, body)

    async def prefix(self):
        self.write(200, PREFIX, len(TAIL))
        await self.head(200, len(PREFIX)+len(TAIL))
        require(await self.reader.readexactly(len(PREFIX)) == PREFIX, 'first frame')

    def abort(self):
        self.writer.get_extra_info('socket').setsockopt(
            socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
        self.writer.transport.abort()


async def point(process, expected):
    """Read the real counters after an event, without timing the event by sleeps."""
    from m14_server import snapshot
    deadline = time.monotonic() + .4
    while True:
        state = snapshot(process)
        if state['held'] == expected:
            return state
        require(time.monotonic() < deadline, f"held {state['held']}, expected {expected}")
        await asyncio.sleep(0)  # yield to the loopback origin


def placement(variant, side, n, m):
    if variant == 'A':
        return [n+m, 0]
    return [m, n] if side else [n, m]


async def boundary(gate, process, variant, endpoints, side, record):
    first, second = endpoints[side], endpoints[-1-side]
    def held(n, m):
        return placement(variant, side, n, m)

    start = gate.entries
    requests = await gate.batch([first]*64 + [second]*63)
    record['at127'] = await point(process, held(64, 63))
    if variant == 'L':
        record['response128'] = await gate.reject(first)
        record['refusal'] = await point(process, held(64, 63))
        requests.append(await gate.enter(second))
        full = held(64, 64)
    else:
        requests.append(await gate.enter(first))
        full = held(65, 63)
    record['at128'] = await point(process, full)
    record['response129'] = await gate.reject(first)
    record['excess'] = await point(process, full)
    record['released_one'] = await requests.pop(0).finish()
    free = full.copy()
    free[side] -= 1
    record['after_release'] = await point(process, free)
    replacement = await gate.enter(first)
    record['refilled'] = await point(process, full)
    requests.append(replacement)
    codes = await asyncio.gather(*(r.finish() for r in requests))
    record['replacement'] = codes[-1]
    record['finished_200'] = 1 + codes.count(200)
    if variant != 'L':
        record['response128'] = codes[-2]
    else:
        record['filled_other'] = codes[-2]
    record['empty'] = await point(process, [0, 0])
    record['entries'] = gate.entries - start


async def cancellation(gate, process, port, side, body):
    request = await gate.enter(port)
    if body:
        await request.prefix()
    held = [0, 0]
    held[side] = 1
    before = await point(process, held)
    request.abort()
    # No upstream headers (or no tail) until the proxy gives the permit back.
    after = await point(process, [0, 0])
    request.peer().close()
    recovery = await gate.enter(port)
    return dict(side=side, body=body, before=before, after=after,
                recovery=await recovery.finish(), empty=await point(process, [0, 0]))


async def faults_and_drain(gate, process, sets, result):
    # Passive health can suppress subsequent requests for 5s. Admit all the
    # test cases first, including the final live streams used to test SIGTERM.
    endpoints = [s['http'] for s in sets]
    n = len(sets)
    alive = [1, int(n == 2)]
    streams = await gate.batch(endpoints)
    await asyncio.gather(*(r.prefix() for r in streams))
    result['streams'] = await point(process, alive)
    faults = await gate.batch(endpoints * 3)
    result['admitted'] = await point(process, [4 * x for x in alive])
    result['origin_503'] = [await r.finish(503, ORIGIN_ERROR) for r in faults[:n]]
    for r in faults[n:2*n]:
        r.peer().close()
    result['transport'] = [await r.read(502, UNAVAILABLE) for r in faults[n:2*n]]
    result['timeouts'] = [await r.read(504, UNAVAILABLE) for r in faults[2*n:]]
    for r in faults[2*n:]:
        r.peer().close()
    result['no_healthy'] = [await gate.reject(p) for p in endpoints]
    result['before_term'] = await point(process, alive)
    process.proc.terminate()
    while not released(sets):
        await asyncio.sleep(0)
    require(process.proc.poll() is None, 'SIGTERM did not wait for streams')
    result['listeners_closed'] = True
    result['stream_sha256'] = []
    for r in streams:
        r.peer().write(TAIL)
        r.peer().close()
        tail = await r.reader.readexactly(len(TAIL))
        require(tail == TAIL, 'truncated stream on shutdown')
        result['stream_sha256'].append(sha(PREFIX+tail))
        r.writer.close()


async def exercise(root, binary, layout, result):
    from m14_server import serving
    gate = Gate()
    async with await asyncio.start_server(gate.accept, IP, 0, backlog=512) as origin:
        port = origin.sockets[0].getsockname()[1]
        result.update(origin_port=port, trials={}, origin_errors=gate.errors)
        direct = await gate.batch([port]*129)
        result['direct_held'] = gate.entries
        codes = await asyncio.gather(*(r.finish() for r in direct))
        result['direct_ok'] = codes.count(200)
        for v in ('A', 'L', 'G'):
            folder = root / ('gate'+v)
            folder.mkdir()
            row = result['trials'][v] = dict(job=dict(variant=v, group='control'))
            with serving(folder, row, binary, layout['product'], port, ports(4), controlled=True) as group:
                sets = row['instances']
                endpoints = [s['http'] for s in sets]
                row['initial_slots'] = await point(group[0], [0, 0])
                row['boundaries'] = []
                for side in range(len(sets)):
                    stage = dict(side=side)
                    row['boundaries'].append(stage)
                    await boundary(gate, group[0], v, endpoints, side, stage)
                row['cancellations'] = []
                for side, p in enumerate(endpoints):
                    for body in (False, True):
                        case = await cancellation(gate, group[0], p, side, body)
                        row['cancellations'].append(case)
                row['injected'] = {}
                await faults_and_drain(gate, group[0], sets, row['injected'])
            row['released'] = released(sets)
    result['origin_entries'] = gate.entries


def check(root: Path, binary: Path, layout: dict, evidence=None) -> dict:
    start = time.monotonic()
    result = {} if evidence is None else evidence
    try:
        asyncio.run(asyncio.wait_for(exercise(root, binary, layout, result), timeout=8))
    finally:
        result['elapsed_s'] = time.monotonic() - start
    validate(result)
    return result


def _check(state, held, acquired, reasons, peak=128):
    require(state['held'] == held and state['peak'] == peak and state['waiters'] == 0,
            f'occupancy expected {held}, peak {peak}')
    require(state['acquired'] == acquired and state['released'] == acquired-sum(held),
            f'permit accounting expected {acquired} admissions')
    require(sum(state['by_owner']) == acquired and
            [a-r for a, r in zip(state['by_owner'], state['returns'], strict=True)] == held,
            'wrong release owner')
    require({k: state['reasons'][k] for k in REASONS} == reasons, 'failure attribution')
    rejected = reasons['local_full'] + reasons['global_full'] + reasons['no_healthy']
    require(sum(state['admission_503']) == rejected and sum(state['attempts']) == acquired+rejected,
            'unexpected retry or 503 count')
    require(state['binding']['unique_free'] == 128-sum(held), 'effective capacity')


def validate(result):
    """Reconstruct the permit ledger from the prescribed arrivals and releases."""
    require(result['direct_held'] == result['direct_ok'] == 129 and not result['origin_errors'],
            'direct origin barrier')
    require(set(result['trials']) == {'A', 'L', 'G'}, 'controlled trial coverage')
    total = 129
    for v, row in result['trials'].items():
        n = 1 if v == 'A' else 2
        require(row['job'] == dict(variant=v, group='control') and row['released']
                and len(row['instances']) == len({s['http'] for s in row['instances']}) == n,
                'controlled listener layout')
        reasons = dict.fromkeys(REASONS, 0)
        _check(row['initial_slots'], [0, 0], 0, reasons, 0)
        binding = row['initial_slots']['binding']
        require(binding['arm'] == v and binding['shared'] == (v == 'G')
                and binding['free_views'] == ([64]*n if v == 'L' else [128]*n),
                'unexpected permit sharing')
        acquired = 0
        for side, stage in zip(range(n), row['boundaries'], strict=True):
            require(stage['side'] == side and stage['entries'] == stage['finished_200'] == 129,
                    'boundary direction or origin admissions')
            half = placement(v, side, 64, 63)
            peak = 127 if side == 0 else 128
            _check(stage['at127'], half, acquired+127, reasons, peak)
            if v == 'L':
                require(stage['response128'] == 503 and stage['filled_other'] == 200,
                        'local refusal or opposite admission')
                reasons['local_full'] += 1
                _check(stage['refusal'], half, acquired+127, reasons, peak)
                event = stage['refusal']['events'][-1]
                require(event['listener'] == side and event['held'] == half
                        and event['branch'] == 'local_full' and event['total'] == 127,
                        'missing spare capacity at the point of denial')
                full = [64, 64]
            else:
                require(stage['response128'] == 200, '128th did not pass')
                full = placement(v, side, 65, 63)
            acquired += 128
            _check(stage['at128'], full, acquired, reasons)
            require(stage['response129'] == 503 and stage['released_one'] == stage['replacement'] == 200,
                    '129th and recovery')
            reasons['local_full' if v == 'L' else 'global_full'] += 1
            _check(stage['excess'], full, acquired, reasons)
            event = stage['excess']['events'][-1]
            require(event['listener'] == side and event['held'] == full
                    and event['total'] == 128, 'wrong occupancy at excess')
            free = full.copy()
            free[side] -= 1
            _check(stage['after_release'], free, acquired, reasons)
            acquired += 1
            _check(stage['refilled'], full, acquired, reasons)
            _check(stage['empty'], [0, 0], acquired, reasons)

        cases = ((i, body) for i in range(n) for body in (False, True))
        for (i, body), c in zip(cases, row['cancellations'], strict=True):
            require((c['side'], c['body'], c['recovery']) == (i, body, 200), 'cancellation case')
            acquired += 1
            _check(c['before'], [1-i, i], acquired, reasons)
            _check(c['after'], [0, 0], acquired, reasons)
            acquired += 1
            _check(c['empty'], [0, 0], acquired, reasons)

        faults = row['injected']
        alive = [1, n-1]
        _check(faults['streams'], alive, acquired+n, reasons)
        acquired += 4*n
        _check(faults['admitted'], [4*x for x in alive], acquired, reasons)
        for key, reason, status in [('origin_503', 'origin_503', 503), ('transport', 'transport_502', 502),
                                    ('timeouts', 'header_timeout', 504), ('no_healthy', 'no_healthy', 503)]:
            require(faults[key] == [status]*n, 'injected '+reason)
            reasons[reason] += n
        _check(faults['before_term'], alive, acquired, reasons)
        require(faults['listeners_closed'] and faults['stream_sha256'] == [sha(PREFIX+TAIL)]*n,
                'truncated or undrained')
        proc, = row['processes']
        require(proc['exit_code'] == 0, 'shutdown status')
        _check(proc['slots'], [0, 0], acquired, reasons)
        require(proc['slots']['lost'] == 0 and proc['slots']['spare_on_denial'] ==
                ([1, 1] if v == 'L' else [0, 0]), 'incomplete controlled events')
        total += acquired
    require(result['origin_entries'] == total, 'unexpected origin entry or retry')
    return True
