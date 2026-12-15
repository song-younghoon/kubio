"""L1. Interrupt one live response while its sibling and a fresh stream survive."""
import asyncio
from pathlib import Path
import ssl
import time

from experiment import digest
from m8 import PROXY, work
from m8_report import require
from m8_server import HOST, IP, ports, process
from m12 import status
from m17_wire import fields, receive, signature


CASES = ('cancel', 'sibling', 'next')
IDS = {'h2': (1, 3, 5), 'h3': (0, 4, 8)}
RESET = {'h2': 8, 'h3': 0x10c}
PREFIX = 1024


def content(label):
    return (label.encode()+b'-') * 2048


def headers(proto, label):
    return [(b':method', b'GET'), (b':scheme', b'https'), (b':authority', HOST.encode()),
            (b':path', f'/api/{proto}/{label}'.encode()), (b'content-length', b'0')]


def config(plain, tls, backend, certs):
    return f'''[server]
http_listen = "{IP}:{plain}"
https_listen = "{IP}:{tls}"
http3 = true

[upstream.api]
targets = ["http://{IP}:{backend}"]
max_in_flight = 2
max_queue = 0
max_idle = 2
retries = 0

[[site]]
host = "{HOST}"
tls = {{ cert = "{certs}/leaf.pem", key = "{certs}/leaf.key" }}
[[site.route]]
path_prefix = "/api"
upstream = "api"
'''


class Fixture:
    def __init__(self, name):
        self.proto = name
        self.send_cancel = asyncio.Event()
        self.release_sibling = asyncio.Event()
        self.disconnected = asyncio.Event()
        self.replies = {}
        self.row = dict(calls=[], errors=[])
        for stream in IDS[name]:
            self.replies[stream] = ({}, bytearray(), asyncio.Event(), asyncio.Event())

    def receive(self, stream, headers=None, data=b'', ended=False):
        head, body, prefix, done = self.replies[stream]
        if headers:
            head.update(headers)
        body.extend(data)
        if len(body) >= PREFIX:
            prefix.set()
        if ended:
            done.set()

    async def exercise(self, folder, send, cancel, wait):
        first, second, third = IDS[self.proto]
        send(first, 'cancel')
        send(second, 'sibling')
        for stream in (first, second):
            await wait(self.replies[stream][2])
        self.row['overlap'] = status(folder)
        self.row['prefix'] = [signature(self.replies[i][1]) for i in (first, second)]
        self.row['cancel_code'] = RESET[self.proto]
        cancel(first, RESET[self.proto])
        self.send_cancel.set()
        await self.disconnected.wait()
        self.row['origin_disconnected'] = True
        # While the sibling is still active, the third request needs the
        # slot just released by the cancelled transfer (origin limit = 2).
        while status(folder)['active_requests'] != 1:
            await asyncio.sleep(.002)
        self.row['after_cancel'] = status(folder)
        send(third, 'next')
        await wait(self.replies[third][3])
        require(not self.replies[second][3].is_set(), 'slow sibling finished before release')
        self.row['completion'] = [third]
        self.release_sibling.set()
        await wait(self.replies[second][3])
        self.row['completion'].append(second)
        self.row['responses'] = [
            dict(stream=i, status=head[b':status'].decode(), label=head[b'x-stream'].decode(),
                 complete=done.is_set(), body=signature(data))
            for i, (head, data, _, done) in self.replies.items()
        ]


async def http2(fixture, folder, port, ca):
    from h2.connection import H2Connection
    from h2.events import DataReceived, ResponseReceived, StreamEnded, StreamReset

    ctx = ssl.create_default_context(cafile=ca)
    ctx.set_alpn_protocols(['h2'])
    reader, writer = await asyncio.open_connection(IP, port, ssl=ctx, server_hostname=HOST)
    fixture.row['alpn'] = writer.get_extra_info('ssl_object').selected_alpn_protocol()
    conn = H2Connection()
    conn.initiate_connection()

    def send(stream, label):
        conn.send_headers(stream, headers('h2', label), end_stream=True)
        writer.write(conn.data_to_send())

    def cancel(stream, code):
        conn.reset_stream(stream, error_code=code)
        writer.write(conn.data_to_send())

    async def wait(done):
        while not done.is_set():
            data = await reader.read(65536)
            require(data, 'early h2 EOF')
            for e in conn.receive_data(data):
                if isinstance(e, DataReceived):
                    conn.acknowledge_received_data(e.flow_controlled_length, e.stream_id)
                    fixture.receive(e.stream_id, data=e.data)
                if isinstance(e, ResponseReceived):
                    fixture.receive(e.stream_id, headers=e.headers)
                if isinstance(e, StreamEnded):
                    fixture.receive(e.stream_id, ended=True)
                if isinstance(e, StreamReset):
                    require(e.stream_id == 1, 'uncancelled h2 stream reset')
            writer.write(conn.data_to_send())

    try:
        await fixture.exercise(folder, send, cancel, wait)
    finally:
        writer.close()


async def http3(fixture, folder, port, ca):
    from aioquic.asyncio import QuicConnectionProtocol, connect
    from aioquic.h3.connection import H3Connection
    from aioquic.h3.events import DataReceived, HeadersReceived
    from aioquic.quic.configuration import QuicConfiguration
    from aioquic.quic.events import HandshakeCompleted

    class Client(QuicConnectionProtocol):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.h3 = H3Connection(self._quic)

        def quic_event_received(self, event):
            if isinstance(event, HandshakeCompleted):
                fixture.row['alpn'] = event.alpn_protocol
            for e in self.h3.handle_event(event):
                if isinstance(e, HeadersReceived):
                    fixture.receive(e.stream_id, headers=e.headers, ended=e.stream_ended)
                if isinstance(e, DataReceived):
                    fixture.receive(e.stream_id, data=e.data, ended=e.stream_ended)

        def send(self, stream, label):
            require(stream == self._quic.get_next_available_stream_id(), 'h3 stream sequence')
            self.h3.send_headers(stream, headers('h3', label), end_stream=True)
            self.transmit()

        def cancel(self, stream, code):
            self._quic.stop_stream(stream, error_code=code)
            self.transmit()

    cfg = QuicConfiguration(is_client=True, alpn_protocols=['h3'], server_name=HOST,
                            cafile=str(ca), verify_mode=ssl.CERT_REQUIRED)
    async with connect(IP, port, configuration=cfg, create_protocol=Client) as client:
        await fixture.exercise(folder, client.send, client.cancel, asyncio.Event.wait)


async def serve(tests, reader, writer):
    # The HTTP/1.1 upstream socket can be reused by successive h2/h3 clients.
    case = tests["h2"]
    label = None
    try:
        while line := await reader.readline():
            method, uri, version = line.decode().split()
            _, api, proto, label = uri.split('/')
            case = tests[proto]
            require((method, api, proto, version) == ('GET', 'api', case.proto, 'HTTP/1.1'),
                    'unexpected multiplexed origin request')
            head = await fields(reader)
            body = await receive(reader, head, 0)
            case.row['calls'].append(dict(label=label, headers=head, body=body,
                                          peer=writer.get_extra_info('peername')[1]))
            payload = content(label)
            size = 2**24 if label == 'cancel' else len(payload)
            writer.write(f'HTTP/1.1 200 OK\r\nContent-Length: {size}\r\n'
                         f'X-Stream: {label}\r\n\r\n'.encode()+payload[:PREFIX])
            await writer.drain()
            if label == 'cancel':
                await case.send_cancel.wait()
                # Keep making progress so a QUIC sender can observe STOP_SENDING
                # at the next write, even when its current frame was delivered.
                for _ in range(256):
                    if reader.at_eof():
                        break
                    writer.write(payload[:PREFIX])
                    await writer.drain()
                    await asyncio.sleep(.002)
                require(reader.at_eof(), 'cancelled origin did not disconnect')
                case.disconnected.set()
                break
            if label == 'sibling':
                await case.release_sibling.wait()
            writer.write(payload[PREFIX:])
            await writer.drain()
            label = None
    except ConnectionError as exc:
        if label == 'cancel' and case.send_cancel.is_set():
            case.disconnected.set()
        else:
            case.row['errors'].append(str(exc))
    except Exception as exc:
        case.row['errors'].append(repr(exc))
    finally:
        writer.close()


async def trial(root, arm, binary, certs):
    folder = root/('mux-'+arm)
    folder.mkdir()
    cfg = folder/'kubio.toml'
    control = folder/'.kubio/kubio.toml.sock'
    tests = {p: Fixture(p) for p in IDS}

    async def accept(reader, writer):
        await serve(tests, reader, writer)

    async with await asyncio.start_server(accept, IP, 0) as server:
        upstream = server.sockets[0].getsockname()[1]
        plain, tls = ports(2)
        cfg.write_text(config(plain, tls, upstream, certs))
        row = dict(plain=plain, tls=tls, upstream=upstream, sha256=digest(binary),
                   config=cfg.read_text())
        with process([binary.resolve(), 'run', '-c', cfg.resolve()], folder, PROXY, False) as proc:
            while not control.is_socket():
                require(proc.poll() is None, 'multiplexed fixture startup')
                await asyncio.sleep(.002)
            for name, client in [('h2', http2), ('h3', http3)]:
                active = tests[name]
                await client(active, folder, tls, certs/'ca.pem')
                while True:
                    active.row['final'] = s = status(folder)
                    if s['connections'] == s['active_requests'] == 0:
                        break
                    await asyncio.sleep(.002)
                row[name] = active.row
        row.update(exit_code=proc.returncode, control_removed=not control.exists())
    return row


def check(root: Path, a: Path, x: Path) -> dict:
    start = time.monotonic()
    certs = work()/'m8-certs'

    async def run():
        return {arm: await trial(root, arm, binary, certs) for arm, binary in zip('AX', (a, x))}

    result = asyncio.run(asyncio.wait_for(run(), 2.9))
    result.update(certs=str(certs), elapsed_s=time.monotonic()-start)
    return result


def validate_stream(rec, proto):
    first, second, third = IDS[proto]
    require(not rec['errors'] and rec['alpn'] == proto, 'stream protocol')
    require(sorted(c['label'] for c in rec['calls']) == sorted(CASES) and
            rec['calls'][-1]['label'] == 'next' and
            len({c['peer'] for c in rec['calls'][:2]}) == 2, 'origin exchange count')
    for c in rec['calls']:
        require(c['body'] == dict(body=signature(b''), trailers={}) and
                int(c['headers'].get('content-length', 0)) == 0 and
                c['headers']['x-forwarded-host'] == HOST and
                c['headers']['x-forwarded-proto'] == 'https', 'authority or secure forwarding')
    require(rec['origin_disconnected'] and rec['cancel_code'] == RESET[proto] and
            rec['completion'] == [third, second], 'stream release order')
    require(rec['prefix'] == [signature(content(c)[:PREFIX]) for c in CASES[:2]], 'prefix')
    for k, active in [('overlap', 2), ('after_cancel', 1), ('final', 0)]:
        state = rec[k]
        require(state['active_requests'] == active and state['connections'] == int(active > 0)
                and state['rejected_total'] == 0, 'stream occupancy')
    for i, label, res in zip(IDS[proto], CASES, rec['responses'], strict=True):
        require(res['stream'] == i and res['status'] == '200' and res['label'] == label and
                res['complete'] == (i != first), 'stream status')
        if i != first:
            require(res['body'] == signature(content(label)), 'stream content')


def validate(result):
    require(0 < result['elapsed_s'] <= 3, 'mux budget')
    for arm in 'AX':
        r = result[arm]
        require(len(r['sha256']) == 64 and r['config'] == config(
                r['plain'], r['tls'], r['upstream'], result['certs'])
                and r['exit_code'] == 0 and r['control_removed'], 'mux process')
        for i, proto in enumerate(IDS, 1):
            validate_stream(r[proto], proto)
            require(r[proto]['final']['requests_total'] == i*3, 'multiplexed request count')
    return True
