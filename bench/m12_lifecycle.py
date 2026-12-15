"""M12 functional checks only. Use an origin gated by the test, never by delays."""
from contextlib import ExitStack, closing
import errno
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from queue import Queue
import signal
import socket
import struct
import tempfile
from threading import Event, Thread
import time

import products
from m8_report import require
from m8_server import HOST, IP, get, ports, process
from m10 import server_config
from run import sha


PREFIX = b'first frame\n'
TAIL = bytes(range(256))*512
ABORT_SIZE = 64 << 20


class Origin(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == '/api':
            self.send_response(200)
            self.send_header('Content-Length', '2')
            self.end_headers()
            self.wfile.write(b'ok')
            return
        route, _, key = self.path.partition('=')
        if route not in ('/api?cancel', '/api?drain') or not key.isdecimal():
            self.send_error(404)
            return
        port = int(key)
        cancel = route == '/api?cancel'
        self.send_response(200)
        self.send_header('Content-Length', str(len(PREFIX)+(ABORT_SIZE if cancel else len(TAIL))))
        self.end_headers()
        self.wfile.write(PREFIX)
        if not cancel:
            if self.server.release.wait(2):
                self.wfile.write(TAIL)
            return

        # Ensure a write is pending even when the downstream HTTP stack
        # detects disconnect only while sending a body frame.
        self.close_connection = True
        self.connection.settimeout(.005)
        try:
            for _ in range(ABORT_SIZE // 32768):
                try:
                    if not self.connection.recv(1):
                        self.server.cancelled.put((port, 'eof'))
                        return
                except TimeoutError:
                    self.wfile.write(TAIL[:32768])
        except BrokenPipeError:
            self.server.cancelled.put((port, 'broken_pipe'))
        except ConnectionResetError:
            self.server.cancelled.put((port, 'reset'))


def wait_until(predicate, reason):
    end = time.monotonic() + 1
    while not predicate():
        require(time.monotonic() < end, reason)
        time.sleep(.003)


def status(path):
    # As in server/admin.rs, avoid sockaddr_un truncation on deep test paths.
    directory = os.open(path.parent, os.O_DIRECTORY)
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(1)
            sock.connect(f'/proc/self/fd/{directory}/{path.name}')
            sock.sendall(b'status\n')
            with sock.makefile('rb') as response:
                require(response.readline() == b'OK\n', 'admin response')
                return json.loads(response.readline())
    finally:
        os.close(directory)


def released(sets):
    with ExitStack() as stack:
        for item in sets:
            for port in (item['http'], item['tls']):
                sock = stack.enter_context(socket.socket())
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.bind((IP, port))
                    sock.listen()
                except OSError as exc:
                    if exc.errno == errno.EADDRINUSE:
                        return False
                    raise
        return True


def stream(stack, port, action):
    client = stack.enter_context(closing(http.client.HTTPConnection(IP, port, timeout=1)))
    client.request('GET', f'/api?{action}={port}', headers={'Host': HOST})
    if action == 'cancel':
        client.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
    response = stack.enter_context(client.getresponse())
    size = len(PREFIX) + (ABORT_SIZE if action == 'cancel' else len(TAIL))
    require(response.status == 200 and response.length == size
            and response.read(len(PREFIX)) == PREFIX, 'stream prefix before release')
    return response


def drain(procs, sets, controls, origin):
    for item, control in zip(sets, controls, strict=True):
        port = item['http']
        with ExitStack() as stack:
            stream(stack, port, 'cancel')
        key, item['cancel'] = origin.cancelled.get(timeout=1)
        require(key == port, 'wrong cancelled origin request')
        require(get(port, '/api') == (200, b'ok'), 'proxy did not recover')
        wait_until(lambda: status(control)['active_requests'] == 0, 'request permit leaked')
        item['recovered'] = True

    with ExitStack() as stack:
        origin.release.clear()
        stack.callback(origin.release.set)
        responses = [stream(stack, item['http'], 'drain') for item in sets]
        for item, control in zip(sets, controls, strict=True):
            item['in_flight'] = status(control)['active_requests']
            require(item['in_flight'] == 1, 'stream not active before shutdown')
        for proc in procs:
            proc.send_signal(signal.SIGTERM)
        # Do not release the tail until every listener is closed and each
        # process is still waiting on its active response.
        wait_until(lambda: released(sets), 'listeners still active during drain')
        require(all(proc.poll() is None for proc in procs), 'early shutdown')
        origin.release.set()
        for item, response in zip(sets, responses, strict=True):
            body = PREFIX + response.read()
            require(body == PREFIX + TAIL, 'truncated stream')
            item.update(stream_bytes=len(body), stream_sha256=sha(body))


def exercise(path, binary, cpus, certs, origin, mode, fail):
    path.mkdir()
    sets, configs, controls, procs = [], [], [], []
    count = 1 if mode == 'A' else 2
    tcp = iter(ports(2*count))
    for i in range(count):
        folder = path/f'config{i}'
        folder.mkdir()
        http_port, tls_port = next(tcp), next(tcp)
        products.configure('kubio', folder, http_port, tls_port, f'{IP}:{origin.server_port}', certs)
        config = folder/'kubio.toml'
        config.write_text(server_config(config.read_text(), 'B' if count == 2 else 'A'))
        sets.append(dict(http=http_port, tls=tls_port, sha256=sha(config.read_bytes())))
        configs.append(config)
        controls.append(folder/'.kubio/kubio.toml.sock')
    record = dict(sets=sets, processes=[])
    with ExitStack() as stack:
        if fail:
            block = stack.enter_context(socket.socket())
            record['occupied'] = sets[1]['http']
            block.bind((IP, record['occupied']))
            block.listen()
        groups = [[cfg] for cfg in configs] if mode == 'C' else [configs]
        for i, group in enumerate(groups):
            cwd = path/f'process{i}'
            cwd.mkdir()
            child = stack.enter_context(process([binary, mode, *group], cwd, cpus, False))
            procs.append(child)
            marker = cwd/'identity.json'
            if fail and i == len(groups)-1:
                require(child.wait(timeout=1) > 0 and not marker.exists(), 'partial startup')
                log = (cwd/'server.log').read_text()
                expected = f"bind {IP}:{record['occupied']}"
                require(expected in log, f'wrong startup error: {log}')
                record['error'] = next(line for line in log.splitlines() if expected in line)
                if mode == 'C':
                    procs[0].send_signal(signal.SIGTERM)
                break
            wait_until(marker.exists, 'server preparation timeout')
            if fail:
                require(get(sets[0]['http'], '/api') == (200, b'ok'), 'C first process')
        if not fail:
            drain(procs, sets, controls, origin)
        for i, child in enumerate(procs):
            code = child.wait(timeout=1)
            if not fail or i < len(procs)-1:
                require(code == 0 and (path/f'process{i}/identity-final.json').is_file(),
                        'incomplete graceful exit')
            require(not Path(f'/proc/{child.pid}').exists(), 'unreaped server')
            record['processes'].append(dict(pid=child.pid, exit_code=code, reaped=True))
    require(released(sets), 'TCP socket leak')
    require(not any(p.exists() for p in controls), 'control socket leak')
    return dict(record, ports_released=True, controls_released=True)


def check(root: Path, binary: Path, cpus: list, certs: Path) -> dict:
    start = time.monotonic()
    result = dict(drain={}, bind_failure={})
    with tempfile.TemporaryDirectory(dir=root) as scratch, ThreadingHTTPServer((IP, 0), Origin) as origin:
        origin.release, origin.cancelled = Event(), Queue()
        thread = Thread(target=origin.serve_forever, args=(.01,), daemon=True)
        thread.start()
        try:
            for name, modes in [('drain', 'ASRC'), ('bind_failure', 'SRC')]:
                for mode in modes:
                    require(time.monotonic() - start < 8, 'functional check budget exhausted')
                    path = Path(scratch).resolve()/(name+mode)
                    result[name][mode] = exercise(path, binary.resolve(), cpus, certs, origin,
                                                  mode, name == 'bind_failure')
        finally:
            origin.release.set()
            origin.shutdown()
            thread.join(timeout=1)
    result['elapsed_s'] = time.monotonic() - start
    require(result['elapsed_s'] <= 10, 'functional check deadline')
    return result
