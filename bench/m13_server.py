"""One common start gate. Release only the listeners belonging to this trial."""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
from types import SimpleNamespace
import time

from experiment import digest
from m8 import work
from m8_report import require
from m8_server import IP, process
from m10 import server_config
from m11 import observed
from m12 import status
import products


def configure(folder, v, endpoints, origin):
    count = 1 if v=='A' else 2
    sets = []
    for i in range(count):
        path = folder/f's{i}'
        path.mkdir()
        http,tls = endpoints[2*i:2*i+2]
        products.configure('kubio',path,http,tls,f'{IP}:{origin}',work()/'m8-certs')
        conf = path/'kubio.toml'
        text = server_config(conf.read_text(),'A' if count==1 else 'B')
        conf.write_text(text)
        sets.append(dict(path=str(path),http=http,tls=tls,config=text,sha256=digest(conf)))
    return sets


def spawn(stack, folder, v, sets, binary, cpus, i):
    count = 2 if v=='C1' else 1
    cwd = folder/f'p{i}'
    cwd.mkdir()
    args = [binary,v,*[Path(s['path'])/'kubio.toml' for s in sets[i::count]]]
    cmd = ['prlimit',f'--nofile={4096//count}:{4096//count}','--',*args]
    proc = stack.enter_context(process(cmd,cwd,cpus,True))
    return SimpleNamespace(proc=proc,cwd=cwd,rec=dict(pid=proc.pid))


def prepared(c,binary,cpus):
    """Collect the OS mapping before a start marker exists, even for process one."""
    pid = c.proc.pid
    marker = c.cwd/'identity.json'
    end = time.monotonic()+2
    while not marker.exists():
        if c.proc.poll() is not None or time.monotonic()>end:
            raise RuntimeError('prepare failed: '+(c.cwd/'server.log').read_text()[-800:])
        time.sleep(.003)
    require(Path(f'/proc/{pid}/exe').resolve()==binary,'wrong server')
    identity = json.loads(marker.read_text())
    euid = int(next(s for s in Path(f'/proc/{pid}/status').read_text().splitlines()
                    if s.startswith('Uid:')).split()[2])
    require(euid==identity['euid']==os.geteuid() and identity['pid']==pid,'server UID or PID')
    c.rec.update(identity=identity,euid=euid,info=observed(pid,cpus),prepared_ns=time.monotonic_ns())


def listeners(group):
    """Verify the fd in each child, the listening inode, endpoint and UID in Linux."""
    inodes = {}
    ports = set()
    for c in group:
        pid = c.proc.pid
        for s in c.rec['identity']['sets']:
            for proto in ('http','https'):
                sock = s[proto+'_socket']
                inode = sock['inode']
                fd = sock['fd']
                port = int(s[proto].split(':')[1])
                require(inode not in inodes and os.readlink(f'/proc/{pid}/fd/{fd}')==f'socket:[{inode}]',
                        'listener ownership')
                inodes[inode] = (pid,fd,port)
                ports.add(port)
    result = []
    for line in Path('/proc/self/net/tcp').read_text().splitlines()[1:]:
        f = line.split()
        addr,p = f[1].split(':')
        port = int(p,16)
        if f[3]!='0A' or port not in ports or addr!='0100007F':
            continue
        inode = int(f[9])
        require(inode in inodes,'foreign listener at requested endpoint')
        pid,fd,expected = inodes.pop(inode)
        require(port==expected and int(f[7])==os.geteuid(),'listener port or UID')
        result.append(dict(pid=pid,fd=fd,inode=inode,port=port,ip=IP,euid=int(f[7]),state=f[3]))
    require(not inodes,'listener absent from /proc')
    return result


def statuses(sets):
    return [status(Path(s['path'])) for s in sets]


@contextmanager
def serving(folder,row,binary,cpus,origin,endpoints):
    v = row['job']['variant']
    if v!='R2':
        endpoints = endpoints[:2]*2
    sets = row['instances'] = configure(folder,v,endpoints,origin)
    group = []
    row['processes'] = []
    with ExitStack() as stack:
        for i in range(2 if v=='C1' else 1):
            c = spawn(stack,folder,v,sets,binary,cpus,i)
            prepared(c,binary,cpus)
            group.append(c)
            row['processes'].append(c.rec)
        row['listening'] = listeners(group)
        row['start_ns'] = time.monotonic_ns()
        for c in group:
            (c.cwd/'start').touch(exist_ok=False)
        # Readiness through control sockets never seeds the application pools.
        row['initial'] = statuses(sets)
        yield group
        for c in group:
            if c.proc.poll() is None:
                c.proc.terminate()
        for c in group:
            c.rec['exit_code'] = c.proc.wait(timeout=1.5)
            require(c.rec['exit_code']==0,'server exit')
            c.rec['final'] = json.loads((c.cwd/'identity-final.json').read_text())
            path = c.cwd/'diag.json'
            if row['job']['group']=='diag':
                c.rec['diag'] = json.loads(path.read_text())
            else:
                require(not path.exists(),'instrumentation active in score')
    require(not any(folder.glob('s*/.kubio/*.sock')),'management socket leak')
