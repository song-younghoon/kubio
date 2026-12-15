"""M5: live reconfiguration, bounded draining and local-only observability."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection, IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import stat
import tempfile
import threading
import time

from core import call, cli, port, run


class Backend(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == '/probe':
            self.server.probes += 1
            self.send_response(204)
            self.end_headers()
            return
        gate = self.server.finish if self.path == '/slow' else self.server.release
        self.send_response(200)
        self.send_header('Content-Length', '8')
        self.end_headers()
        self.wfile.write(b'old-')
        self.wfile.flush()
        gate.wait(8)
        try:
            self.wfile.write(b'done')
        except OSError:
            pass


def source(address, backend, body):
    return f'''[server]
http_listen = "127.0.0.1:{address}"
access_log = true
[server.limits]
grace_s = 1
[upstream.api]
targets = ["http://127.0.0.1:{backend}"]
health_path = "/probe"
health_interval_ms = 100
[[site]]
host = "localhost"
tls = "off"
[[site.route]]
path = "/"
respond = {{status = 200, body = "{body}"}}
[[site.route]]
path = "/slow"
upstream = "api"
[[site.route]]
path = "/hang"
upstream = "api"
'''


def client(address):
    return HTTPConnection('127.0.0.1', address, timeout=4)


def readings(pid, file):
    status = json.loads(cli(file, 'status'))
    proc = Path(f'/proc/{pid}')
    rss = int((proc / 'status').read_text().split('VmRSS:')[1].split()[0])
    return {
        'rss_kib': rss,
        'fds': len(list((proc / 'fd').iterdir())),
        'threads': len(list((proc / 'task').iterdir())),
        'tasks': status['runtime_tasks'],
    }


def under_load(address, file, backend, pid):
    stop = threading.Event()

    def load(reuse):
        count = 0
        with closing(client(address)) as c:
            while not stop.is_set():
                body, response = call(c, '/')
                assert body in (b'A', b'B') and response.getheader('x-request-id'), body
                if not reuse:
                    c.close()
                count += 1
                time.sleep(.001)
        return count

    samples = []
    with ThreadPoolExecutor(3) as pool, closing(client(address)) as existing:
        workers = [pool.submit(load, keep) for keep in (True, True, False)]
        assert call(existing, '/')[0] == b'A'
        connection = existing.sock
        try:
            for i in range(24):
                version = 'A' if i % 2 else 'B'
                file.write_text(source(address, backend, version))
                cli(file, 'reload')
                assert call(existing, '/')[0] == version.encode()
                file.write_text(source(address, backend, 'poison') + 'invalid = "secret-value"\n')
                assert b'secret-value' not in cli(file, 'reload', False)
                assert call(existing, '/')[0] == version.encode()
                assert connection is existing.sock
                if i % 6 == 5:
                    time.sleep(.05)
                    samples.append(readings(pid, file))
        finally:
            stop.set()
        counts = [f.result() for f in workers]
        assert min(counts) >= 10, counts
    # Compare successive groups after worker and allocator warm-up. Reserve
    # two descriptors for concurrent health checks and short-lived connections.
    first = samples[0]
    for sample in samples[1:]:
        assert sample['fds'] <= first['fds'] + 2, samples
        assert sample['threads'] <= first['threads'] + 2, samples
        assert sample['rss_kib'] <= first['rss_kib'] + 8192, samples
        assert sample['tasks'] <= first['tasks'] + 4, samples
    print(f'M5 load successes={sum(counts)} failures=0 poison=0 samples={samples}')


def open_stream(c, path):
    c.request('GET', path, headers={'Host': 'localhost'})
    response = c.getresponse()
    assert response.status == 200 and response.read(4) == b'old-'
    return response


def verify(base, backend):
    address = port()
    path = base / 'server.toml'
    path.write_text(source(address, backend.server_port, 'A'))
    logfile = base / 'access.log'
    with logfile.open('wb') as logs, run(path, address, stderr=logs) as server:
        sock = base / '.kubio/server.toml.sock'
        assert stat.S_ISSOCK(sock.stat().st_mode)
        assert stat.S_IMODE(sock.stat().st_mode) == 0o600
        assert stat.S_IMODE(sock.parent.stat().st_mode) == 0o700
        with closing(client(address)) as c:
            _, result = call(c, '/?key=private-query', Authorization='Bearer private-token',
                             Cookie='id=private-cookie')
            request_id = int(result.getheader('x-request-id'))
            for command in ('metrics', 'reload', 'status', 'stop'):
                call(c, '/' + command, status=404)

        under_load(address, path, backend.server_port, server.pid)
        status = json.loads(cli(path, 'status'))
        assert status['reload_success_total'] == status['reload_failure_total'] == 24
        assert status['healthy_targets'] == 1 and status['bytes_total'] > 0
        assert status['4xx'] >= 4 and status['5xx'] == status['rejected_total'] == 0
        metrics = cli(path, 'metrics').decode()
        assert 'kubio_reload_success_total 24\n' in metrics and 'kubio_connections ' in metrics
        assert 'request_id' not in metrics and 'private-' not in metrics and '/' not in metrics
        # After reloads only one 100ms background probe loop should remain.
        before = backend.probes
        time.sleep(.45)
        assert 1 <= backend.probes - before <= 6, backend.probes - before

        with closing(client(address)) as c:
            old = open_stream(c, '/slow')
            keep = c.sock
            assert json.loads(cli(path, 'status'))['active_requests'] >= 1
            path.write_text(source(address, backend.server_port, 'B'))
            cli(path, 'reload')
            backend.finish.set()
            assert old.read() == b'done'
            assert call(c, '/')[0] == b'B' and c.sock is keep

            with socket.socket() as conflict:
                conflict.bind(('127.0.0.1', 0))
                conflict.listen()
                path.write_text(source(conflict.getsockname()[1], backend.server_port, 'poison'))
                assert b'bind' in cli(path, 'reload', False)
                assert call(c, '/')[0] == b'B'
            path.write_text(source(address, backend.server_port, 'poison').replace('grace_s = 1', 'grace_s = 2'))
            assert b'restart' in cli(path, 'reload', False)
            assert call(c, '/')[0] == b'B'

            old = open_stream(c, '/hang')
            path.write_text(source(address, backend.server_port, 'C'))
            started = time.monotonic()
            cli(path, 'reload')
            try:
                old.read()
                raise AssertionError('retired stream survived grace period')
            except IncompleteRead:
                elapsed = time.monotonic() - started
                assert .8 <= elapsed <= 3, elapsed
            finally:
                backend.release.set()

        new_address = port()
        path.write_text(source(new_address, backend.server_port, 'D'))
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: cli(path, 'reload'), range(2)))
        with closing(client(new_address)) as c:
            assert call(c, '/')[0] == b'D'
        assert json.loads(cli(path, 'status'))['reload_success_total'] == 28
        assert cli(path, 'stop').strip() == b'draining'
        assert server.wait(timeout=4) == 0
    assert not sock.exists()
    raw = logfile.read_text()
    assert 'private-' not in raw and 'secret-value' not in raw
    rows = [json.loads(line) for line in raw.splitlines()]
    assert any(row.get('request_id') == request_id and row['status'] == 200 and row['bytes'] == 1
               and row['elapsed_us'] >= 0 for row in rows)
    print(f'M5 old response completed, long stream stopped after {elapsed:.3f}s, '
          'bind rollback, new listener, private control, log redaction OK')


if __name__ == '__main__':
    with ThreadingHTTPServer(('127.0.0.1', 0), Backend) as upstream, tempfile.TemporaryDirectory() as tmp:
        upstream.finish = threading.Event()
        upstream.release = threading.Event()
        upstream.probes = 0
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        try:
            verify(Path(tmp), upstream)
        finally:
            upstream.finish.set()
            upstream.release.set()
            upstream.shutdown()
