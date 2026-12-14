"""Real verified QUIC, HTTP/2 and HTTP/1.1 on the same ephemeral HTTPS port."""
import asyncio
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import threading
from http.server import ThreadingHTTPServer

from aioquic.asyncio import QuicConnectionProtocol, connect
from aioquic.h3.connection import H3Connection
from aioquic.h3.events import DataReceived, HeadersReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import HandshakeCompleted
from core import Backend, cli, port, run
from tls import ports

DATA = b'kubio-h3' * 8192


class Client(QuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.h3 = H3Connection(self._quic)
        self.replies = {}
        self.alpn = None

    def quic_event_received(self, event):
        if isinstance(event, HandshakeCompleted):
            self.alpn = event.alpn_protocol
        for item in self.h3.handle_event(event):
            if isinstance(item, (HeadersReceived,DataReceived)):
                headers, data, done = self.replies[item.stream_id]
                if isinstance(item, HeadersReceived):
                    headers.update(item.headers)
                else:
                    data.extend(item.data)
                if item.stream_ended:
                    done.set()

    async def request(self, path, body=b''):
        stream = self._quic.get_next_available_stream_id()
        headers, data, done = self.replies[stream] = ({}, bytearray(), asyncio.Event())
        fields = [(b':method',b'POST' if body else b'GET'), (b':scheme',b'https'),
                  (b':authority',b'localhost'), (b':path',path)]
        if body:
            fields.append((b'content-length',str(len(body)).encode()))
        self.h3.send_headers(stream, fields, end_stream=not body)
        if body:
            self.h3.send_data(stream,body,end_stream=True)
        self.transmit()
        await asyncio.wait_for(done.wait(), 4)
        assert headers[b':status'] == b'200', (headers,data[:80])
        return bytes(data)


async def exercise(cert, addr, file):
    cfg = QuicConfiguration(is_client=True,alpn_protocols=['h3'],server_name='localhost',
                            cafile=str(cert),verify_mode=ssl.CERT_REQUIRED)
    async with connect('127.0.0.1',addr,configuration=cfg,create_protocol=Client) as client:
        assert client.alpn == 'h3'
        static,proxy = await asyncio.gather(client.request(b'/'),
                                           client.request(b'/api?name=a%20b',b'test'))
        assert static == DATA
        assert json.loads(proxy)[:2] == ['/api?name=a%20b','test']
        assert await client.request(b'/version') == b'v1'
        file.write_text(file.read_text().replace('v1','v2'))
        cli(file,'reload')
        assert await client.request(b'/version') == b'v2'


def fallback(cert, addr, enabled):
    ctx = ssl.create_default_context(cafile=str(cert))
    c = http.client.HTTPSConnection('localhost',addr,context=ctx,timeout=3)
    c.request('GET','/')
    r = c.getresponse()
    assert r.status == 200 and r.read() == DATA and r.version == 11
    assert (r.getheader('alt-svc') == f'h3=":{addr}"; ma=300') if enabled else not r.getheader('alt-svc')
    c.close()
    output = subprocess.check_output(['curl','-q','--noproxy','*','--http2','--cacert',cert,
                '--resolve',f'localhost:{addr}:127.0.0.1','-sSf','-w','%{http_version}',
                f'https://localhost:{addr}/'],timeout=4)
    assert output == DATA+b'2'


def test(base, backend):
    plain, addr = ports(2)
    file = base / 'server.toml'
    cert = base / '.kubio/tls/root.pem'
    (base/'public').mkdir()
    (base/'public/index.html').write_bytes(DATA)
    file.write_text(f'''[server]
http_listen="127.0.0.1:{plain}"
https_listen="127.0.0.1:{addr}"
http3=true
[[site]]
host="localhost"
[[site.route]]
path_prefix="/api"
proxy="http://127.0.0.1:{backend.server_port}"
[[site.route]]
path="/version"
respond={{status=200,body="v1"}}
[[site.route]]
files={{root="public"}}
''')
    if lean := os.getenv('KUBIO_LEAN'):
        p = subprocess.run([lean,'check','-c',file],capture_output=True,timeout=5)
        assert p.returncode and b'http3' in p.stderr
    with run(file,plain):
        fallback(cert,addr,True)
        asyncio.run(asyncio.wait_for(exercise(cert,addr,file),10))
        file.write_text(file.read_text().replace('http3=true','http3=false'))
        cli(file,'reload')
        fallback(cert,addr,False)
    # Hold UDP ourselves. H1/H2 must continue and a failed QUIC bind must not advertise H3.
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as udp:
        udp.bind(('127.0.0.1',addr))
        with run(file,plain):
            file.write_text(file.read_text().replace('http3=false','http3=true'))
            assert b'QUIC bind' in cli(file,'reload',False)
            fallback(cert,addr,False)
    print('M6 OK: verified ALPN h3, concurrent static/proxy, reload, Alt-Svc, UDP off, h2 and h1')


if __name__=='__main__':
    with tempfile.TemporaryDirectory() as d, ThreadingHTTPServer(('127.0.0.1',0),Backend) as server:
        threading.Thread(target=server.serve_forever,daemon=True).start()
        try:
            test(Path(d),server)
        finally:
            server.shutdown()
