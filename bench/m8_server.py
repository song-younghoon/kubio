"""Local isolated processes and byte-for-byte common proxy checks."""
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import signal
import ssl
import subprocess as sp
import sys
import time
import uuid

from run import DATA, HERE, TYPE, sha
sys.path.insert(0, str(HERE.parent / 'tests'))
from tls import openssl, ports

IP, HOST = '127.0.0.1', 'manual.test'


@contextmanager
def process(cmd, folder, cpus, scoped, nginx=False):
    env = dict(os.environ, HOME=str(folder), XDG_DATA_HOME=str(folder), XDG_CONFIG_HOME=str(folder),
               GOMAXPROCS=str(len(cpus)), TOKIO_WORKER_THREADS=str(len(cpus)))
    prefix = ['taskset','-c',','.join(map(str, cpus))]
    if scoped:
        prefix = ['systemd-run','--user','--scope','--quiet','--expand-environment=no',
                  '--unit=kubio-m8-'+uuid.uuid4().hex,'--property=MemoryAccounting=yes',*prefix]
    log = folder / 'server.log'
    with log.open('ab') as stderr:
        proc = sp.Popen([*prefix,*cmd], env=env, cwd=folder, start_new_session=True,
                        stdout=sp.PIPE, stderr=stderr)
        try:
            yield proc
        except BaseException:
            if proc.poll() and log.exists():
                print(log.read_text(errors='replace')[-1200:], file=sys.stderr)
            raise
        finally:
            try:
                if proc.poll() is None:
                    proc.send_signal(signal.SIGQUIT if nginx else signal.SIGTERM)
                proc.wait(timeout=.8)
            except sp.TimeoutExpired:
                pass
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=.3)
                proc.stdout.close()


def observe(pid, cpus, scoped):
    status = Path(f'/proc/{pid}')
    actual = sorted(os.sched_getaffinity(pid))
    group = (status/'cgroup').read_text().strip().split(':')[-1]
    if sorted(cpus) != actual or (scoped and '/kubio-m8-' not in group):
        raise ValueError((actual, group))
    limits = Path('/sys/fs/cgroup') / group.lstrip('/')
    return dict(cpus=actual, threads=len(list((status/'task').iterdir())),
                quota={p.name:p.read_text().strip() for p in (limits/'cpu.max', limits/'memory.max') if p.exists()},
                fd_limit=next(s.split()[3:5] for s in (status/'limits').read_text().splitlines()
                              if s.startswith('Max open files')))


def get(port, path):
    c = http.client.HTTPConnection(IP, port, timeout=1)
    try:
        c.request('GET', path, headers={'Host':HOST})
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


def stats(port):
    status, payload = get(port, '/__stats')
    assert status == 200
    return json.loads(payload)


def ready(proc, port):
    until = time.monotonic()+3
    while proc.poll() is None and time.monotonic() < until:
        try:
            if get(port, '/api') == (200, DATA):
                return
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(.01)
    raise RuntimeError(f'no verified /api response on {port}')


def parity(port, origin):
    direct = port == origin
    c = http.client.HTTPConnection(IP, port, timeout=2)
    cases = [('/api', None, DATA), ('/api/users?x=%2F', None, DATA),
             ('/api/big', None, DATA*1024),
             ('/api/echo?q=%2F', b'body', b'/api/echo?q=%2F body'),
             ('/api/echo', b'x'*4096, b'/api/echo '+b'x'*4096)]
    cases.append(('/healthz', None, b'ok') if direct else ('/apix', None, None))
    cases.append(('/api/echo', b'y'*4097, b'too large\n'))
    initial = before = stats(origin)
    observed = []
    try:
        for path, body, expected in cases:
            method = 'POST' if body else 'GET'
            code = 404 if expected is None else 413 if body and len(body)>4096 else 200
            c.request(method, path, body, headers={'Host': HOST})
            r = c.getresponse()
            data = r.read()
            after = stats(origin)
            calls = after['calls'] - before['calls']
            checked = dict(path=path, method=method, status=r.status, bytes=len(data), sha256=sha(data),
                           mime=r.getheader('Content-Type'), length=r.getheader('Content-Length'),
                           encoding=r.getheader('Content-Encoding'), origin_calls=calls)
            assert code == r.status and calls == int(code != 404), (checked, after)
            if calls:
                assert (method, path) == (after['method'], after['uri']), (checked, after)
                assert after['h1']-before['h1'] == 1
                assert data == expected and checked['mime'].lower() == TYPE and not checked['encoding'], checked
                assert checked['length'] in (None,str(len(data))), checked
                if direct:
                    assert checked['length']==str(len(data))
                    if code == 413:
                        assert r.getheader('X-Content-Type-Options') == 'nosniff'
            if len(observed) == 1:
                assert after['connections'] - initial['connections'] <= 1, 'no upstream reuse'
            observed.append(checked)
            before = after
    finally:
        c.close()
    return observed


def secure(port, certs):
    import socket
    import h2.connection
    import h2.events
    out = {}
    for proto in ('http/1.1', 'h2'):
        ctx = ssl.create_default_context(cafile=str(certs/'ca.pem'))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.set_alpn_protocols([proto])
        with socket.create_connection((IP, port), timeout=2) as raw, ctx.wrap_socket(raw,server_hostname=HOST) as s:
            assert s.selected_alpn_protocol() == proto
            if proto == 'http/1.1':
                s.sendall(b'GET /api HTTP/1.1\r\nHost: manual.test\r\n\r\n')
                r = http.client.HTTPResponse(s)
                r.begin()
                status, body = r.status, r.read()
            else:
                h = h2.connection.H2Connection()
                h.initiate_connection()
                h.send_headers(1, [(':method','GET'),(':scheme','https'),(':authority',HOST),
                                   (':path','/api')], end_stream=True)
                status, body, done = None, b'', False
                while not done:
                    s.sendall(h.data_to_send())
                    block = s.recv(65536)
                    assert block
                    for event in h.receive_data(block):
                        if isinstance(event, h2.events.ResponseReceived):
                            status = int(dict(event.headers)[b':status'])
                        if isinstance(event, h2.events.DataReceived):
                            body += event.data
                        if isinstance(event, h2.events.StreamEnded):
                            done = True
            assert (status,body) == (200,DATA), (proto, status, len(body))
            out[proto] = dict(tls=s.version(), alpn=s.selected_alpn_protocol(), sha256=sha(body))
    return out
