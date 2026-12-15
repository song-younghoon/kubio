"""Fixed request counts for PGO. Only the Kubio server writes a profile."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import socket
import ssl
import subprocess
import tempfile
import time

from experiment import digest
from m8_report import require
from m8_server import HOST, IP, openssl, ports, stats
from run import DATA

ASSET = b'kubio training\n'.ljust(16384, b'.')
BULK = DATA * 1024


def plan():
    # "streams" is the maximum batch submitted before waiting per connection.
    # The gRPC calls are sequential bidirectional streams on one channel.
    jobs = []
    for name, protocol, connections, streams, rounds, response_bytes in [
        ('catalog', 'http', 16, 1, 64, len(DATA)),
        ('orders', 'http', 64, 1, 16, 512),
        ('secure-orders', 'https', 16, 1, 64, 4096),
        ('new-tls', 'https', 16, 1, 8, len(DATA)),
        ('static', 'http', 64, 1, 12, len(ASSET)),
        ('search', 'h2', 4, 16, 16, len(DATA)),
        ('mobile', 'h3', 1, 8, 16, len(DATA)),
        ('echo', 'grpc', 1, 1, 16, None),
        ('stream', 'http', 16, 1, 1, len(BULK)),
        ('missing', 'http', 8, 1, 1, 7),
        ('cancel', 'http', 4, 1, 1, len(BULK)),
        ('after-reload', 'http', 1, 1, 1, 2),
    ]:
        jobs.append(dict(name=name, protocol=protocol, connections=connections,
                         streams=streams, rounds=rounds, requests=connections*streams*rounds,
                         response_bytes=response_bytes, fresh_each=name == 'new-tls'))
    return dict(jobs=jobs, requests=sum(j['requests'] for j in jobs),
                excluded=['2 KiB c48', '1 KiB c32/c128', '64 KiB proxy',
                          'h2 1x32', 'h2 4x8', '12000 RPS'],
                estimate_s=dict(startup=3, requests=16, shutdown=3), limit_s=35)


def config(http, tls, backend, grpc_port):
    text = f'''[server]
http_listen = "{IP}:{http}"
https_listen = "{IP}:{tls}"
http3 = true
[server.limits]
grace_s = 1
[upstream.rust]
targets = ["http://{IP}:{backend}"]
'''
    for host, enabled in [('shop.test', False), ('blog.test', False), (HOST, True)]:
        policy = '{ cert = "leaf.pem", key = "leaf.key" }' if enabled else '"off"'
        text += f'''
[[site]]
host = "{host}"
tls = {policy}
[[site.route]]
path = "/orders"
method = "POST"
headers = {{ X-Region = "north" }}
query = {{ mode = "full" }}
request_headers = {{ X-Service = "sales" }}
response_headers = {{ X-Result = "saved" }}
rewrite = "/api/echo"
upstream = "rust"
[[site.route]]
path = "/kubio.Local/Echo"
proxy = "h2c://{IP}:{grpc_port}"
[[site.route]]
path = "/asset.txt"
files = {{ root = "public" }}
[[site.route]]
path = "/missing"
respond = {{ status = 404, body = "missing" }}
[[site.route]]
path = "/version"
respond = {{ status = 200, body = "v1" }}
[[site.route]]
path_prefix = "/catalog"
strip_prefix = true
upstream = "rust"
[[site.route]]
path_prefix = "/api"
upstream = "rust"
'''
    return text


def exchange(job, index):
    name = job['name']
    if name in ('orders', 'secure-orders'):
        query = f'?mode=full&item={index}&src=a%20b'
        prefix = f'/api/echo{query} '.encode()
        body = b'X' * (job['response_bytes'] - len(prefix))
        return '/orders' + query, body, prefix + body
    if name == 'static':
        return '/asset.txt', b'', ASSET
    if name in ('stream', 'cancel'):
        return f'/api/big?part={index}', b'', BULK
    if name == 'missing':
        return '/missing', b'', b'missing'
    if name == 'after-reload':
        return '/version', b'', b'v2'
    return f'/catalog/items/{index}?lang=en&page={index % 5}', b'', DATA


async def session(job, lane, port, ctx):
    from m17_wire import fields
    writer = None
    opened = 0
    try:
        for i in range(job['rounds']):
            if writer is None:
                reader, writer = await asyncio.open_connection(
                    IP, port, ssl=ctx, server_hostname=HOST if ctx else None)
                opened += 1
                if ctx:
                    require(writer.get_extra_info('ssl_object').selected_alpn_protocol()
                            == 'http/1.1', 'TLS training ALPN')
            index = lane + i * job['connections']
            host = HOST if ctx else ('shop.test', 'blog.test')[index % 2]
            path, body, expected = exchange(job, index)
            method = 'POST' if body else 'GET'
            writer.write((f'{method} {path} HTTP/1.1\r\nHost: {host}\r\n'
                          f'X-Region: north\r\nX-Item: {index}\r\n'
                          f'Content-Length: {len(body)}\r\n\r\n').encode() + body)
            await writer.drain()
            status = 404 if job['name'] == 'missing' else 200
            require((await reader.readline()).split()[:2] == [b'HTTP/1.1', str(status).encode()],
                    'training HTTP status ' + job['name'])
            head = await fields(reader)
            if body:
                require(head.get('x-result') == 'saved', 'response header edit')
            require(head.get('content-length') == str(len(expected)), 'response length')
            if job['name'] == 'cancel':
                require(await reader.readexactly(4096) == expected[:4096], 'stream prefix')
                writer.transport.abort()
                writer = None
            else:
                require(await reader.readexactly(len(expected)) == expected, 'response bytes')
                if job['fresh_each']:
                    writer.close()
                    writer = None
    finally:
        if writer:
            writer.close()
    return opened


class Batch:
    """Reuse the verified M18 h2/QUIC clients with independent training URIs."""
    def __init__(self, job, lane):
        self.job, self.lane = job, lane
        self.row = {}
        self.pending = {}

    def receive(self, stream, headers=None, data=b'', ended=False):
        head, body, done = self.pending[stream]
        if headers:
            head.update(headers)
        body.extend(data)
        if ended:
            done.set()

    async def exercise(self, folder, send, cancel, wait):
        h2 = self.job['protocol'] == 'h2'
        stream = 1 if h2 else 0
        for page in range(self.job['rounds']):
            for item in range(self.job['streams']):
                self.pending[stream] = ({}, bytearray(), asyncio.Event())
                send(stream, f'items/{self.lane}/{item}?page={page}')
                stream += 2 if h2 else 4
            for head, body, done in self.pending.values():
                await wait(done)
                require(head[b':status'] == b'200' and body == DATA, 'multiplexed response')
            self.pending.clear()
        require(self.row['alpn'] == self.job['protocol'], 'multiplexed ALPN')


def grpc_echo(folder, tls, backend, rounds):
    import grpc

    def echo(messages, context):
        yield from messages
        context.set_trailing_metadata((('result', 'complete'),))

    with ThreadPoolExecutor(max_workers=2) as pool:
        server = grpc.server(pool)
        handler = grpc.stream_stream_rpc_method_handler(echo)
        server.add_generic_rpc_handlers((
            grpc.method_handlers_generic_handler('kubio.Local', {'Echo': handler}),))
        require(server.add_insecure_port(f'{IP}:{backend}') == backend, 'gRPC origin')
        server.start()
        try:
            trust = grpc.ssl_channel_credentials((folder / 'ca.pem').read_bytes())
            options = (('grpc.ssl_target_name_override', HOST), ('grpc.enable_http_proxy', 0),
                       ('grpc.enable_retries', 0))
            with grpc.secure_channel(f'{IP}:{tls}', trust, options) as channel:
                call = channel.stream_stream('/kubio.Local/Echo')
                for i in range(rounds):
                    messages = [str(i).encode(), b'x' * 512]
                    stream = call(iter(messages), timeout=3)
                    require(list(stream) == messages and
                            dict(stream.trailing_metadata())['result'] == 'complete',
                            'gRPC message or trailer mismatch')
        finally:
            server.stop(0).wait(2)


def admin(folder, operation):
    fd = os.open(folder / '.kubio', os.O_RDONLY | os.O_DIRECTORY)
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(2)
            sock.connect(f'/proc/self/fd/{fd}/kubio.toml.sock')
            sock.sendall(operation.encode() + b'\n')
            with sock.makefile() as reply:
                require(reply.readline() == 'OK\n', operation)
                return reply.read()
    finally:
        os.close(fd)


def training_ready(folder):
    # The control socket exists while a new process is still preparing TLS.
    if not (folder / '.kubio/kubio.toml.sock').is_socket():
        return False
    try:
        status = json.loads(admin(folder, 'status'))
    except (FileNotFoundError, ConnectionRefusedError):
        return False
    return status.get('ready') == 1 and status.get('generation') == 1


def validate(result):
    schedule = plan()
    require(result['exit_code'] == 0 and result['requests'] == schedule['requests'],
            'incomplete training')
    expected_calls = 0
    for job, row in zip(schedule['jobs'], result['jobs'], strict=True):
        require(all(row[k] == v for k, v in job.items()), 'training schedule changed')
        sessions = job['requests'] if job['fresh_each'] else job['connections']
        require(row['observed'] == job['requests'] and row['sessions'] == sessions,
                'training requests or sessions missing')
        if job['name'] not in ('static', 'missing', 'echo', 'after-reload'):
            expected_calls += job['requests']
    require(result['origin']['calls'] == result['origin']['h1'] == expected_calls,
            'training origin calls')
    final = result['final']
    require(final['requests_total'] == schedule['requests'] and final['4xx'] == 8 and
            final['5xx'] == final['rejected_total'] == final['reload_failure_total'] == 0
            and final['reload_success_total'] == 1, 'training server counters')
    return result


async def workload(folder, http, tls, grpc_port):
    from m18_mux import http2, http3
    ca = folder / 'ca.pem'
    ctx = ssl.create_default_context(cafile=ca)
    ctx.set_alpn_protocols(['http/1.1'])
    jobs = []
    previous = 0
    for job in plan()['jobs']:
        start = time.monotonic()
        if job['name'] == 'after-reload':
            cfg = folder / 'kubio.toml'
            cfg.write_text(cfg.read_text().replace('"v1"', '"v2"'))
            require(admin(folder, 'reload') == 'reloaded\n', 'configuration reload')
        protocol = job['protocol']
        opened = job['connections']
        if protocol == 'grpc':
            grpc_echo(folder, tls, grpc_port, job['rounds'])
        elif protocol in ('h2', 'h3'):
            client = http2 if protocol == 'h2' else http3
            await asyncio.gather(*(client(Batch(job, i), folder, tls, ca)
                                   for i in range(opened)))
        else:
            secure = protocol == 'https'
            opened = sum(await asyncio.gather(*(
                session(job, i, tls if secure else http, ctx if secure else None)
                for i in range(opened))))
        current = json.loads(admin(folder, 'status'))['requests_total']
        count = current - previous
        require(count == job['requests'], f'{job["name"]} training count {count}')
        jobs.append(dict(**job, observed=count, sessions=opened, elapsed_s=time.monotonic()-start))
        previous = current
    return jobs


@contextmanager
def child(args, folder, env):
    with (folder / 'stderr.log').open('ab') as log:
        proc = subprocess.Popen(args, cwd=folder, env=env, stdout=subprocess.PIPE, stderr=log)
        try:
            yield proc
        finally:
            try:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=2)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                proc.stdout.close()


def train(binary: Path, directory: Path, origin: Path, env: dict):
    start = time.monotonic()
    require(Path(env['LLVM_PROFILE_FILE']).is_absolute(), 'absolute LLVM_PROFILE_FILE required')
    require('LLVM_PROFILE_FILE' not in os.environ, 'profile environment must be server-only')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='fixture-', dir=directory) as tmp:
        folder = Path(tmp)
        openssl(folder)
        (folder / 'public').mkdir()
        (folder / 'public/asset.txt').write_bytes(ASSET)
        http, tls, grpc_port = ports(3)
        with child([origin.resolve()], folder, dict(os.environ, TOKIO_WORKER_THREADS='2')) as rust:
            require(select.select([rust.stdout], [], [], 2)[0], 'Rust origin startup')
            addr = rust.stdout.readline().decode().strip()
            require(addr.startswith(IP + ':'), 'non-loopback origin')
            backend = int(addr.split(':')[1])
            text = config(http, tls, backend, grpc_port)
            (folder / 'kubio.toml').write_text(text)
            control = folder / '.kubio/kubio.toml.sock'
            with child([binary.resolve(), 'run', '-c', 'kubio.toml'], folder, env) as server:
                while not training_ready(folder):
                    if server.poll() is not None or time.monotonic()-start > 3:
                        raise RuntimeError((folder / 'stderr.log').read_text()[-1200:])
                    time.sleep(.005)
                sha = digest(Path(f'/proc/{server.pid}/exe'))
                require(sha == digest(binary), 'instrumented executable mismatch')
                jobs = asyncio.run(asyncio.wait_for(workload(folder, http, tls, grpc_port), 22))
                final = json.loads(admin(folder, 'status'))
                upstream = stats(backend)
                require(server.poll() is None, 'premature training exit')
            require(server.returncode == 0 and not control.exists(), 'training shutdown failed')
            require(rust.poll() is None, 'premature origin exit')
        return validate(dict(exit_code=server.returncode, jobs=jobs, requests=final['requests_total'],
                             final=final, origin=upstream, pid=server.pid, sha256=sha,
                             config=text, ca_sha256=digest(folder / 'ca.pem'),
                             elapsed_s=time.monotonic()-start))
