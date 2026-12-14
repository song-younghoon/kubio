"""Real binary + independent backend, no DNS, no fixed ports, no external dependencies."""
from contextlib import contextmanager
import base64
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time

BIN = Path(os.environ['KUBIO']).resolve()
EXAMPLES = Path(__file__).resolve().parent.parent / 'examples'


def port():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        return listener.getsockname()[1]


def cli(file, command, ok=True):
    p = subprocess.run([BIN, command, '-c', file], capture_output=True, timeout=8)
    assert (p.returncode == 0) == ok, (command, p.stdout, p.stderr)
    return p.stdout if ok else p.stderr


@contextmanager
def run(file, address, stderr=None):
    server = subprocess.Popen([BIN, 'run', '-c', file], stderr=stderr)
    try:
        for _ in range(300):
            assert server.poll() is None, server.returncode
            try:
                with socket.create_connection(('127.0.0.1', address), timeout=.2):
                    break
            except OSError:
                time.sleep(.01)
        else:
            raise TimeoutError('kubio startup')
        yield server
    finally:
        if server.poll() is None:
            server.terminate()
        try:
            assert server.wait(timeout=5) == 0
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
            raise


def call(conn, path, method='GET', data=None, host='localhost', status=200, **headers):
    conn.request(method, path, data, headers={'Host': host, **headers})
    r = conn.getresponse()
    body = r.read()
    assert r.status == status, (r.status, path, body[:120])
    return body, r


class Backend(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    seen = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = self.rfile.read(int(self.headers.get('Content-Length', '0')))
        status = 200
        if self.path == '/auth':
            status = 204 if (self.headers.get('Cookie') == 'allow' and
                             self.headers.get('X-Forwarded-Host') == 'api.localhost' and
                             self.headers.get('X-Forwarded-Uri') == '/private') else 403
            result = b''
        else:
            self.seen.append(self.path)
            result = json.dumps([self.path, body.decode(), self.headers.get('X-Demo'),
                                 self.headers.get('Authorization')]).encode()
        self.send_response(status)
        self.send_header('Content-Length', str(len(result)))
        self.end_headers()
        self.wfile.write(result)

    do_POST = do_GET


def m1(base, url):
    address = port()
    (base / 'public').mkdir()
    (base / 'public/index.html').write_bytes(b'hello')
    file = base / 'server.toml'
    conf = f'''[server]
http_listen="127.0.0.1:{address}"
[[site]]
host="localhost"
tls="off"
[[site.route]]
path="/healthz"
respond={{status=200, body="ok"}}
[[site.route]]
path_prefix="/api"
proxy="{url}"
[[site.route]]
files={{root="./public"}}
'''
    file.write_text(conf)
    cli(file, 'check')
    assert not (base / '.kubio').exists()
    with run(file, address):
        c = http.client.HTTPConnection('127.0.0.1', address, timeout=3)
        assert call(c, '/healthz', host='LOCALHOST:9876')[0] == b'ok'
        sock = c.sock
        assert call(c, '/')[0] == b'hello'
        body, response = call(c, '/', 'HEAD')
        assert body == b'' and response.getheader('Content-Length') == '5'
        cli(file, 'check')  # same address already in use
        assert json.loads(call(c, '/api/echo?a=%2F&a=2', 'POST', 'payload')[0])[:2] == [
            '/api/echo?a=%2F&a=2', 'payload']
        assert json.loads(call(c, '/api')[0])[0] == '/api'
        call(c, '/apix', status=404)
        call(c, '/healthz', host='unknown', status=404)
        assert sock and sock is c.sock
        c.close()
    for change in ['leak="dont-print-me"', 'respond={status=201}', 'files={root="."}',
                   '[[site.route]]\nrespond={status=200}', '[[site]]\nhost="LOCALHOST"\nproxy="http://localhost"',
                   '[[site]]\nhost="site"\n[[site.route]]\nupstream="missing"']:
        file.write_text(conf + change + '\n')
        error = cli(file, 'check', False)
        assert b'dont-print-me' not in error and b'server.toml:' in error, error
        cli(file, 'run', False)
    print('M1 OK: check, run, keep-alive, GET/HEAD, POST, query, 404, invalid configurations, SIGTERM')


def m2(base, url):
    address = port()
    file = base / 'server.toml'
    # Argon2id fixture for a test-only user
    digest = '$argon2id$v=19$m=8192,t=1,p=1$jx3MJpqPgMrMzJ3WKdBc9A$V4A6W4DyjnOmPf+5Wo9mo8qDMgXvofvBXF17NC6cX1o'
    file.write_text(f'''[server]
http_listen="127.0.0.1:{address}"
[[site]]
host="*.localhost"
tls="off"
[[site.route]]
respond={{status=200,body="wildcard"}}
[[site]]
host="api.localhost"
tls="off"
errors={{404="missing"}}
[[site.route]]
path="/old"
redirect="/new"
[[site.route]]
method="POST"
path_prefix="/api"
query={{q="a b"}}
headers={{x-match="ok"}}
strip_prefix=true
request_headers={{x-demo="added"}}
response_headers={{x-result="served"}}
proxy="{url}"
[[site.route]]
path="/private"
forward_auth="{url}/auth"
proxy="{url}"
[[site.route]]
path="/basic"
basic_auth={{user="reader",hash="{digest}"}}
rewrite="/secure"
proxy="{url}"
''')
    with run(file, address):
        c = http.client.HTTPConnection('127.0.0.1', address, timeout=5)
        assert call(c, '/', host='other.localhost')[0] == b'wildcard'
        call(c, '/', host='a.b.localhost', status=404)
        host = 'api.localhost'
        assert call(c, '/old', host=host, status=308)[1].getheader('Location') == '/new'
        assert call(c, '/api?q=a+b', host=host, status=404)[0] == b'missing'
        call(c, '/api?q=a+b', 'POST', host=host, status=404)
        result, r = call(c, '/api/n?q=a+b', 'POST', 'X', host, **{'X-Match':'ok'})
        assert r.getheader('X-Result') == 'served'
        assert json.loads(result) == ['/n?q=a+b', 'X', 'added', None]
        count = len(Backend.seen)
        for path in ['/basic', '/%62asic']:
            call(c, path, host=host, status=401)
        call(c, '/basic', host=host, status=401, Authorization='Basic eDp5')
        call(c, '/private', host=host, status=403)
        assert len(Backend.seen) == count
        token = base64.b64encode(b'reader:fixture').decode()
        result = call(c, '/basic?x', host=host, Authorization='Basic ' + token)[0]
        assert json.loads(result) == ['/secure?x', '', None, None]
        call(c, '/private', host=host, Cookie='allow')
        assert len(Backend.seen) == count + 2
        c.close()
    print('M2 OK: matching, host isolation, redirect, transformations, auth gates, custom errors')


def limits_and_control(base, url):
    deep = base / ('deep-' * 24)
    deep.mkdir()
    file = deep/'server.toml'
    addr = port()
    config = f'''[server]
http_listen = "127.0.0.1:{addr}"
[server.limits]
body_bytes = 4
[[site]]
host = "localhost"
tls = "off"
[[site.route]]
path = "/"
respond = {{status=200,body="ok"}}
[[site.route]]
proxy = "{url}"
'''
    file.write_text(config)
    with run(file,addr) as proc:
        assert 'targets' in json.loads(cli(file,'status'))
        c = http.client.HTTPConnection('127.0.0.1',addr,timeout=3)
        size=len(Backend.seen)
        call(c, '/body', 'POST', '12345', status=413)
        assert len(Backend.seen)==size
        c.close()
        assert json.loads(call(c,'/body','POST','1234')[0])[1]=='1234'
        c.close()
        file.write_text(config.replace('body_bytes = 4','body_bytes = 5'))
        assert b'restart' in cli(file,'reload',False)
        assert b'kubio_target_healthy' in cli(file,'metrics')
        assert b'draining' in cli(file,'stop')
        assert proc.wait(timeout=5)==0
    file.write_text(config.replace('body_bytes = 4','body_bytes = 0'))
    assert b'limits' in cli(file,'check',False)
    for field in ['tls = "unsupported"','unknown = "redact-this"','errors={"0404"="bad"}']:
        file.write_text(config.replace('tls = "off"',field))
        error=cli(file,'check',False)
        assert b'redact-this' not in error
    print('Limits and control OK: deep path, metrics, body limit, failed reload, stop')


if __name__ == '__main__':
    assert subprocess.check_output([BIN, '--version']).startswith(b'kubio ')
    for file in EXAMPLES.glob('*.toml'):
        cli(file, 'check')
    with ThreadingHTTPServer(('127.0.0.1', 0), Backend) as backend, tempfile.TemporaryDirectory() as d:
        threading.Thread(target=backend.serve_forever, daemon=True).start()
        try:
            for test in [m1, m2, limits_and_control]:
                test(Path(d), f'http://127.0.0.1:{backend.server_port}')
        finally:
            backend.shutdown()
