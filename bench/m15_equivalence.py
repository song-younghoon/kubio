"""M15 L1: one shared loopback origin, one HTTP/1.1 connection per product binary."""
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import time

from experiment import digest
from m8 import PROXY
from m8_report import require
from m8_server import IP, ports, process
from m12 import status

DATE = 'Mon, 01 Jan 2024 00:00:00 GMT'
# Method, client target, expected origin target, route edit, request bytes.
CASES = [
    ('GET', '/api', '/', 'strip', b''),
    ('GET', '/fixed?x=%2F&x=2', '/changed?x=%2F&x=2', 'rewrite', b''),
    ('POST', '/%61pi/a%20b?z=+&z=%20', '/a%20b?z=+&z=%20', 'strip', b'\xff\x00hello'),
    ('HEAD', '/plain/item', '/plain/item', None, b''),
    ('POST', '/api?empty=', '/?empty=', 'strip', b''),
    ('PUT', '/fixed?y=%23', '/changed?y=%23', 'rewrite', bytes(range(256))),
    ('GET', '/plain/no-edits', '/plain/no-edits', None, b''),
    ('GET', '/api/next?x=3', '/next?x=3', 'strip', b''),
]


def config(port, origin):
    return f'''[server]
http_listen = "{IP}:{port}"
access_log = true
[upstream.shared]
targets = ["http://{IP}:{origin}"]
max_in_flight = 128
max_idle = 32

[[site]]
host = "localhost"
tls = "off"
[[site.route]]
path_prefix = "/api"
strip_prefix = true
request_headers = {{ x-route = "strip" }}
response_headers = {{ x-result = "strip" }}
upstream = "shared"
[[site.route]]
path = "/fixed"
rewrite = "/changed"
request_headers = {{ x-route = "rewrite" }}
response_headers = {{ x-result = "rewrite" }}
upstream = "shared"
[[site.route]]
path_prefix = "/plain"
upstream = "shared"
'''


def requests():
    for i, (method, target, _, _, body) in enumerate(CASES, 1):
        headers = [['Host', 'localhost' if i % 2 else f'LOCALHOST:{8000+i}']]
        if target != '/plain/no-edits':
            headers.extend([
                ['X-Trace', f'first-{i}'], ['X-Trace', f'second-{i}'], ['X-Route', f'input-{i}'],
                ['Connection', 'X-Drop'], ['Connection', 'keep-alive, X-Other'],
                ['X-Drop', 'one'], ['X-Other', 'two'], ['X-Forwarded-For', 'untrusted'],
                ['X-Forwarded-Host', 'untrusted'], ['X-Forwarded-Proto', 'untrusted'],
                ['X-Forwarded-Uri', '/untrusted'], ['Forwarded', 'for=untrusted'],
                ['X-Real-IP', 'untrusted'],
            ])
        if method in ('POST', 'PUT'):
            headers.append(['Content-Length', str(len(body))])
        yield dict(method=method, target=target, headers=headers, body_hex=body.hex())


def payload(path, body):
    return path.encode('ascii') + b'\x00' + body


class Origin(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    disable_nagle_algorithm = True
    timeout = 1

    def log_message(self, *_):
        pass

    def do_GET(self):
        n = int(self.headers.get('Content-Length', 0))
        stream = self.command == 'PUT'
        prefix = self.rfile.read(8) if stream else b''
        if stream:
            self.server.upload.set()
        body = prefix + self.rfile.read(n - len(prefix))
        self.server.received.append(dict(method=self.command, target=self.path,
            version=self.request_version, headers=[list(p) for p in self.headers.raw_items()],
            body_hex=body.hex(), prefix_hex=prefix.hex()))
        data = payload(self.path, body)
        self.send_response_only(201 if stream else 200)
        self.send_header('Date', DATE)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Connection', 'X-Hop')
        self.send_header('X-Hop', 'private')
        self.send_header('X-Result', 'origin')
        self.send_header('Set-Cookie', 'a=1')
        self.send_header('Set-Cookie', 'b=2')
        self.end_headers()
        if stream:
            self.wfile.write(data[:8])
            if not self.server.download.wait(.7):
                self.close_connection = True
                return
            data = data[8:]
        if self.command != 'HEAD':
            self.wfile.write(data)

    do_HEAD = do_POST = do_PUT = do_GET


def exchange(client, request, origin):
    method = request['method']
    client.putrequest(method, request['target'], skip_host=True, skip_accept_encoding=True)
    for k, v in request['headers']:
        client.putheader(k, v)
    body = bytes.fromhex(request['body_hex'])
    stream = method == 'PUT'
    client.endheaders(body[:8] if stream else body)
    if stream:
        # Neither side gets the tail until the opposite side has read the first eight bytes.
        require(origin.upload.wait(.6), 'buffered request')
        client.send(body[8:])
    with client.getresponse() as response:
        prefix = response.read(8) if stream else b''
        if stream:
            origin.download.set()
        return dict(version=response.version, status=response.status, reason=response.reason,
                    headers=[list(p) for p in response.getheaders()], prefix_hex=prefix.hex(),
                    body_hex=(prefix + response.read()).hex())


def run(folder, binary, port, server, inputs):
    folder.mkdir(parents=True)
    cfg = folder/'kubio.toml'
    cfg.write_text(config(port, server.server_port))
    control = folder/'.kubio/kubio.toml.sock'
    server.received, server.upload, server.download = [], threading.Event(), threading.Event()
    clients, peers = [], []
    with process([binary.resolve(), 'run', '-c', cfg.resolve()], folder, PROXY, False) as proc:
        deadline = time.monotonic() + .6
        while not control.is_socket():
            require(proc.poll() is None and time.monotonic() < deadline, 'startup')
            time.sleep(.003)
        initial = status(folder)
        with closing(HTTPConnection(IP, port, timeout=.6)) as conn:
            conn.connect()
            first = conn.sock
            for request in inputs:
                clients.append(exchange(conn, request, server))
                require(conn.sock is first, 'downstream connection replaced')
                peers.append(first.getsockname()[1])
            final = status(folder)
        proc.terminate()
        code = proc.wait(timeout=.5)
    return dict(sha256=digest(binary), port=port, config=cfg.read_text(), peer_ports=peers,
                initial=initial, final=final, exit_code=code, control_removed=not control.exists(),
                client=clients, origin=server.received)


def check(root: Path, a: Path, b: Path) -> dict:
    with ThreadingHTTPServer((IP, 0), Origin) as server:
        thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        try:
            inputs = list(requests())
            result = dict(origin_port=server.server_port, inputs=inputs)
            for arm, binary, port in zip('AB', (a, b), ports(2), strict=True):
                result[arm] = run(root/('equivalence-'+arm), binary, port, server, inputs)
            return result
        finally:
            server.shutdown()
            thread.join()


def values(record, key):
    return [v for k, v in record['headers'] if k.lower() == key]


def validate(result):
    """Compare ordered fields and bytes as observed. No Date, ID or header normalization."""
    require(result['inputs'] == list(requests()), 'different client inputs')
    a, b = result['A'], result['B']
    require(a['origin'] == b['origin'] and a['client'] == b['client'], 'A/B mismatch')
    for arm in (a, b):
        require(arm['config'] == config(arm['port'], result['origin_port']), 'config')
        require(arm['exit_code'] == 0 and arm['control_removed'], 'shutdown')
        require(len(arm['peer_ports']) == len(CASES) and len(set(arm['peer_ports'])) == 1,
                'connection reuse')
        end = arm['final']
        require(arm['initial']['requests_total'] == 0 and end['requests_total'] == len(CASES)
                and end['connections'] == 1 and end['active_requests'] == end['rejected_total'] == 0,
                'request accounting')
    rows = zip(CASES, result['inputs'], a['origin'], a['client'], strict=True)
    for i, ((method, _, path, edit, body), req, seen, reply) in enumerate(rows, 1):
        data = payload(path, body)
        stream = method == 'PUT'
        require(seen['version'] == 'HTTP/1.1' and seen['method'] == method
                and seen['target'] == path and seen['body_hex'] == body.hex()
                and seen['prefix_hex'] == (body[:8].hex() if stream else ''), 'origin request')
        require(reply['version'] == 11 and reply['status'] == (201 if stream else 200)
                and reply['body_hex'] == ('' if method == 'HEAD' else data.hex())
                and reply['prefix_hex'] == (data[:8].hex() if stream else ''), 'client response')
        expected = {'host': [f"{IP}:{result['origin_port']}"], 'x-forwarded-for': [IP],
                    'x-forwarded-host': values(req, 'host'), 'x-forwarded-proto': ['http'],
                    'x-route': [edit] if edit else values(req, 'x-route'),
                    'x-trace': values(req, 'x-trace'), 'connection': [], 'x-drop': [],
                    'x-other': [], 'x-forwarded-uri': [], 'forwarded': [], 'x-real-ip': []}
        for key, vals in expected.items():
            require(values(seen, key) == vals, f'origin {i} {key}')
        for key, vals in {'set-cookie': ['a=1', 'b=2'], 'x-result': [edit or 'origin'],
                          'date': [DATE], 'x-request-id': [str(i)], 'x-hop': [],
                          'content-length': [str(len(data))]}.items():
            require(values(reply, key) == vals, f'client {i} {key}')
