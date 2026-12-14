"""Count syscalls for 500 identical successful requests without measuring latencies."""
import gzip
import sys
import http.client
import os
from pathlib import Path
import signal
import socket
import subprocess as sp
import tempfile
import time

encode = '--gzip' in sys.argv
with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as tmp:
    base = Path(tmp)
    (base/'public').mkdir()
    (base/'public/file.txt').write_bytes(b'X'*1024)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1',0))
        port = listener.getsockname()[1]
    cfg = base/'test.toml'
    cfg.write_text(f'''[server]
http_listen="127.0.0.1:{port}"
[[site]]
host="localhost"
tls="off"
[[site.route]]
files={{root="./public"}}
''')
    if encode:
        cfg.write_text(cfg.read_text().replace('tls="off"','tls="off"\ncompress=true').replace(
            'files={root="./public"}','respond={status=200,body="'+('X'*1024)+'"}'))
    p = sp.Popen(['taskset','-c',','.join(map(str, sorted(os.sched_getaffinity(0))[:2])),
                  'strace','-f','-c','-e','futex,pread64,openat2,epoll_wait,epoll_pwait,write',
                  os.environ['KUBIO'],'run','-c',cfg], start_new_session=True)
    try:
        for _ in range(200):
            if p.poll() is not None:
                raise RuntimeError('strace failed')
            if (base/'.kubio/test.toml.sock').exists():
                break
            time.sleep(.01)
        c = http.client.HTTPConnection('127.0.0.1',port,timeout=3)
        for _ in range(500):
            c.request('GET','/file.txt',headers={'Host':'localhost','Accept-Encoding':'gzip' if encode else 'identity'})
            r = c.getresponse()
            payload=gzip.decompress(r.read()) if encode else r.read()
            assert r.status==200 and payload==b'X'*1024
        c.close()
        sp.run([os.environ['KUBIO'],'stop','-c',cfg],check=True,timeout=5)
        assert p.wait(timeout=5)==0
    finally:
        if p.poll() is None:
            os.killpg(p.pid,signal.SIGTERM)
            p.wait(timeout=5)
