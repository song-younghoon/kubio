"""L1 only. Compare HTTP/1 request and response bytes and connection lifetimes."""
import asyncio
from hashlib import sha256
from pathlib import Path
import socket
import struct
import time
from typing import NamedTuple

from experiment import digest
from m8 import PROXY
from m8_report import require
from m8_server import HOST, IP, ports, process
from m12 import status
from m15_equivalence import DATE
from m16_gate import config


class Case(NamedTuple):
    label: str
    upload: int
    download: int

    def request_line(self):
        method = 'POST' if self.upload else 'GET'
        return f'{method} /api/{self.label}?x=%2F&x=2 HTTP/1.1'


PREFIX = 4096
CASES = [
    Case('empty', 0, 0),
    Case('small', 0, 1024),
    Case('medium', 0, 65536),
    Case('large', 2*1024**2+17, 2*1024**2+43),
    Case('again', 0, 1024),
    Case('trailers', 65539, 65541),
    Case('idle', 0, 1024),       # Idle origin sends FIN without Connection: close.
    Case('close', 0, 65536),     # Explicit origin close, downstream stays alive.
    Case('cut', 0, 65536),       # Origin truncates after the client saw a prefix.
    Case('recovered', 0, 1024),
    Case('cancel', 0, 65536),    # Client resets mid-body while origin waits.
    Case('last', 0, 1024),
]
BY_LINE = {c.request_line(): c for c in CASES}


def data(c, upload):
    # Different byte sequences for equal lengths and for the two directions.
    size = c.upload if upload else c.download
    seed = sha256(f'{c.label}-{upload}'.encode()).digest()
    return (seed*(size//len(seed)+1))[:size]


def signature(body):
    return dict(size=len(body), sha256=sha256(body).hexdigest())


async def fields(reader):
    result = {}
    while (line := await reader.readline()) != b'\r\n':
        key, value = line.decode('ascii').strip().split(':', 1)
        key = key.lower()
        require(key not in result, 'duplicate fixture header '+key)
        result[key] = value.strip()
    return result


async def receive(reader, headers, expected, prefix_seen=None):
    trailers = {}
    if headers.get('transfer-encoding') == 'chunked':
        require('content-length' not in headers, 'ambiguous framing')
        body = bytearray()
        while size := int(await reader.readline(), 16):
            require(0 < size <= expected-len(body), 'bad chunk length')
            body.extend(await reader.readexactly(size))
            require(await reader.readexactly(2) == b'\r\n', 'chunk delimiter')
        trailers = await fields(reader)
    else:
        require('transfer-encoding' not in headers, 'unexpected encoding')
        body = bytearray()
        while len(body) < expected:
            n = PREFIX if not body else 65536
            body.extend(await reader.readexactly(min(n, expected-len(body))))
            if prefix_seen is not None:
                prefix_seen.set()
                await asyncio.sleep(.001)  # Pace the origin reader or downstream reader.
    return dict(body=signature(body), trailers=trailers)


async def send(writer, c, upload, prefix_seen):
    payload = data(c, upload)
    if c.label == 'trailers':
        writer.write(b'Transfer-Encoding: chunked\r\nTrailer: X-End\r\n\r\n')
        for i in range(0, len(payload), 8179):
            part = payload[i:i+8179]
            writer.write(f'{len(part):x}\r\n'.encode()+part+b'\r\n')
        value = b'uploaded' if upload else b'downloaded'
        writer.write(b'0\r\nX-End: '+value+b'\r\n\r\n')
    else:
        if payload or not upload:
            writer.write(f'Content-Length: {len(payload)}\r\n'.encode())
        writer.write(b'\r\n'+payload[:PREFIX])
        if c.label in ('large', 'cut', 'cancel') and payload:
            await writer.drain()
            # The receiver must observe the prefix before we send any more.
            await prefix_seen.wait()
            if c.label != 'large':
                return
        for i in range(PREFIX, len(payload), 65536):
            writer.write(payload[i:i+65536])
            await writer.drain()
            if c.label == 'large':
                await asyncio.sleep(.001)
    await writer.drain()


async def eof(reader):
    try:
        require(await reader.read(1) == b'', 'unexpected bytes after interrupted response')
    except ConnectionResetError:
        pass


class Origin:
    def __init__(self):
        self.peers = set()

    def reset(self, row):
        self.row = row
        self.uploaded = asyncio.Event()
        self.downloaded = {c.label: asyncio.Event() for c in CASES}
        self.closed = {c.label: asyncio.Event() for c in CASES}

    async def accept(self, reader, writer):
        self.peers.add(writer)
        port = writer.get_extra_info('peername')[1]
        try:
            while line := await reader.readline():
                line = line.decode('ascii').rstrip()
                c = BY_LINE[line]
                head = await fields(reader)
                body = await receive(reader, head, c.upload,
                                     self.uploaded if c.label == 'large' else None)
                self.row['origin'].append(dict(port=port, line=line, headers=head, **body))
                writer.write(f'HTTP/1.1 200 OK\r\nDate: {DATE}\r\nX-Reply: {c.label}\r\n'
                             'Content-Type: application/octet-stream\r\n'.encode())
                if c.label == 'close':
                    writer.write(b'Connection: close\r\n')
                await send(writer, c, False, self.downloaded[c.label])
                if c.label in ('idle', 'close', 'cut', 'cancel'):
                    if c.label == 'idle':
                        await self.downloaded[c.label].wait()
                        writer.write_eof()
                    if c.label in ('idle', 'cancel'):
                        await eof(reader)
                    writer.close()
                    self.row['closed'].append(c.label)
                    self.closed[c.label].set()
                    return
        except Exception as exc:
            self.row['errors'].append(repr(exc))
        finally:
            writer.close()
            self.peers.remove(writer)

    async def client(self, port):
        writer = None
        try:
            for c in CASES:
                if writer is None:
                    reader, writer = await asyncio.open_connection(IP, port)
                peer = writer.get_extra_info('sockname')[1]
                writer.write(f'{c.request_line()}\r\nHost: {HOST}\r\nX-Case: {c.label}\r\n'
                             'X-Forwarded-For: forged\r\n'.encode())
                if c.label == 'trailers':
                    writer.write(b'Connection: TE\r\nTE: trailers\r\n')
                await send(writer, c, True, self.uploaded)
                line = (await reader.readline()).decode('ascii').rstrip()
                require(line == 'HTTP/1.1 200 OK', 'unexpected status '+line)
                head = await fields(reader)
                interrupted = c.label in ('cut', 'cancel')
                body = await receive(reader, head, PREFIX if interrupted else c.download,
                                     self.downloaded[c.label] if c.label == 'large' else None)
                self.row['client'].append(dict(port=peer, line=line, headers=head,
                                               complete=not interrupted, **body))
                self.downloaded[c.label].set()
                if interrupted:
                    if c.label == 'cut':
                        await eof(reader)
                        writer.close()
                    else:
                        sock = writer.get_extra_info('socket')
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
                        writer.transport.abort()
                    writer = None
                if c.label in ('idle', 'close', 'cut', 'cancel'):
                    await self.closed[c.label].wait()
        finally:
            if writer is not None:
                writer.close()


async def exercise(root, a, b):
    fixture = Origin()
    async with await asyncio.start_server(fixture.accept, IP, 0) as server:
        upstream = server.sockets[0].getsockname()[1]
        result = dict(origin_port=upstream)
        try:
            for arm, binary, port in zip('AB', (a, b), ports(2), strict=True):
                folder = root/('wire-'+arm)
                folder.mkdir()
                cfg = folder/'kubio.toml'
                cfg.write_text(config(port, upstream))
                control = folder/'.kubio/kubio.toml.sock'
                row = result[arm] = dict(port=port, config=cfg.read_text(), sha256=digest(binary),
                                         origin=[], client=[], errors=[], closed=[])
                fixture.reset(row)
                with process([binary.resolve(), 'run', '-c', cfg.resolve()], folder, PROXY, False) as proc:
                    while not control.is_socket():
                        require(proc.poll() is None, 'wire startup')
                        await asyncio.sleep(.002)
                    await fixture.client(port)
                    while True:
                        row['final'] = status(folder)
                        if not row['final']['connections'] and not row['final']['active_requests']:
                            break
                        await asyncio.sleep(.002)
                row.update(exit_code=proc.returncode, control_removed=not control.exists())
                while fixture.peers:
                    await asyncio.sleep(.002)
        finally:
            server.close()
            for writer in list(fixture.peers):
                writer.close()
    return result


def check(root: Path, a: Path, b: Path) -> dict:
    start = time.monotonic()
    result = asyncio.run(asyncio.wait_for(exercise(root, a, b), 3))
    result['elapsed_s'] = time.monotonic()-start
    return result


def validate(result):
    for arm in 'AB':
        r = result[arm]
        require(len(r['sha256']) == 64 and r['config'] == config(r['port'], result['origin_port'])
                and r['exit_code'] == 0 and r['control_removed'] and not r['errors'], 'wire process')
        s = r['final']
        require(s['requests_total'] == len(CASES) and s['rejected_total'] == 0
                and s['connections'] == s['active_requests'] == 0, 'wire final occupancy')
        require(r['closed'] == ['idle', 'close', 'cut', 'cancel'], 'closure sequence')
        require(len(r['origin']) == len(r['client']) == len(CASES), 'missing or repeated exchange')
        for i, (c, req, res) in enumerate(zip(CASES, r['origin'], r['client'], strict=True)):
            a, b = req['headers'], res['headers']
            require(req['line'] == c.request_line() and a['x-case'] == c.label
                    and a['host'] == f"{IP}:{result['origin_port']}" and a['x-forwarded-for'] == IP
                    and a['x-forwarded-host'] == HOST and a['x-forwarded-proto'] == 'http'
                    and req['body'] == signature(data(c, True)), 'origin input '+c.label)
            require(res['line'] == 'HTTP/1.1 200 OK' and b['x-reply'] == c.label
                    and b['content-type'] == 'application/octet-stream' and b['date'] == DATE
                    and 'connection' not in b, 'client headers '+c.label)
            full = c.label not in ('cut', 'cancel')
            body = data(c, False)
            require(res['complete'] is full and res['body'] == signature(body if full else body[:PREFIX]),
                    'client bytes '+c.label)
            if c.label == 'trailers':
                require(all(h.get('transfer-encoding') == 'chunked'
                            and h.get('trailer', '').lower() == 'x-end'
                            and 'content-length' not in h for h in (a, b))
                        and a['te'] == 'trailers' and req['trailers'] == {'x-end':'uploaded'}
                        and res['trailers'] == {'x-end':'downloaded'}, 'wire trailers')
            else:
                require(not req['trailers'] and not res['trailers'] and
                        int(a.get('content-length', '0')) == c.upload and
                        int(b['content-length']) == c.download, 'fixed framing')
            if i:
                previous = CASES[i-1].label
                same_client = r['client'][i-1]['port'] == res['port']
                same_origin = r['origin'][i-1]['port'] == req['port']
                require(same_client == (previous not in ('cut', 'cancel')), 'client reuse '+c.label)
                if previous in ('idle', 'close', 'cut', 'cancel'):
                    require(not same_origin, 'unsafe reuse '+c.label)
                elif i <= 4:
                    require(same_origin, 'completed connection not reused '+c.label)
    for side in ('client', 'origin'):
        def canonical(arm):
            return [{k:v for k,v in rec.items() if k != 'port'} for rec in result[arm][side]]
        require(canonical('A') == canonical('B'), 'different '+side+' data')
    return True
