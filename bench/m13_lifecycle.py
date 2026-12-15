"""Functional runs only. No selection or reseeding of client source ports."""
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from pathlib import Path
from queue import Queue
import socket
from threading import Event, Thread
import time

from m8_report import require
from m8_server import IP, get, ports
from m12_lifecycle import Origin, PREFIX, TAIL, released, stream, wait_until
from m13_server import configure, prepared, serving, spawn, statuses
from run import sha


def collision(folder,binary,v,cpus,port):
    endpoints = ports(4)
    if v!='R2':
        endpoints[2] = endpoints[0]
    # A deliberately different TLS endpoint on set 1 forces failure after
    # HTTP bind. The controller must never release the first process's gate.
    sets = configure(folder,v,endpoints,port)
    procs = []
    with ExitStack() as stack:
        holder = stack.enter_context(socket.socket())
        holder.bind((IP,endpoints[3]))
        holder.listen()
        for i in range(2 if v=='C1' else 1):
            c = spawn(stack,folder,v,sets,binary,cpus,i)
            procs.append(c)
            if v=='C1' and i==0:
                prepared(c,binary,cpus)
            else:
                code = c.proc.wait(timeout=2)
                error = (c.cwd/'server.log').read_text()
                require(code>0 and f'bind {IP}:{endpoints[3]}' in error
                        and not (c.cwd/'identity.json').exists(),'wrong startup failure: '+error[-400:])
        require(not any((p.cwd/'start').exists() for p in procs),'partial release')
        if v=='C1':
            procs[0].proc.terminate()
            require(procs[0].proc.wait(timeout=1)==0,'first process exit')
        require(holder.getsockopt(socket.SOL_SOCKET,socket.SO_ACCEPTCONN)==1,'lost collision socket')
    # Test each distinct endpoint once after the private holder exits.
    for p in set(endpoints):
        with socket.socket() as check:
            check.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
            check.bind((IP,p))
            check.listen()
    require(not any(folder.glob('s*/.kubio/*.sock')),'control leak')
    return dict(occupied=endpoints[3],error=error.strip()[-400:],codes=[c.proc.returncode for c in procs],
                pids=[c.proc.pid for c in procs],released=True,gate_opened=False)


def lifecycle(folder,binary,v,cpus,origin):
    row = dict(job=dict(variant=v,group='functional'))
    with serving(folder,row,binary,cpus,origin.server_port,ports(4)) as group:
        sets = row['instances']
        unique = list({s['http']:s for s in sets}.values())
        cancellations = []
        for s in sets:
            port = s['http']
            with ExitStack() as stack:
                stream(stack,port,'cancel')
                counts = [r['active_requests'] for r in statuses(sets)]
                require(sum(counts)==1,'single active stream')
            key,how = origin.cancelled.get(timeout=1)
            require(key==port and get(port,'/api')==(200,b'ok'),'cancel recovery')
            wait_until(lambda: not any(r['active_requests'] for r in statuses(sets)),'permit leak')
            cancellations.append(dict(set=counts.index(1),origin=how,recovered=True))
        with ExitStack() as stack:
            origin.release.clear()
            stack.callback(origin.release.set)
            responses = [stream(stack,s['http'],'drain') for s in sets for _ in range(4)]
            active = [r['active_requests'] for r in statuses(sets)]
            require(sum(active)==len(responses),'drain accounting')
            for c in group:
                c.proc.terminate()
            wait_until(lambda: released(unique),'listeners not closed')
            require(all(not sum(active[i::len(group)]) or c.proc.poll() is None
                        for i,c in enumerate(group)),'premature exit')
            origin.release.set()
            for response in responses:
                require(PREFIX+response.read()==PREFIX+TAIL,'truncated response')
            for c in group:
                require(c.proc.wait(timeout=1)==0,'drain exit')
    require(released(unique),'socket leak')
    return dict(active=active,cancellations=cancellations,stream_sha256=sha(PREFIX+TAIL),
                pids=[p['pid'] for p in row['processes']],codes=[p['exit_code'] for p in row['processes']],
                released=True,listening=row['listening'])


def check(root,binary,cpus):
    start = time.monotonic()
    result = dict(drain={},collision={})
    with ThreadingHTTPServer((IP,0),Origin) as origin:
        origin.release,origin.cancelled = Event(),Queue()
        thread = Thread(target=origin.serve_forever,args=(.01,),daemon=True)
        thread.start()
        try:
            for v in ('A','R2','R1','C1'):
                path = root/('drain'+v)
                path.mkdir()
                result['drain'][v] = lifecycle(path,binary,v,cpus,origin)
                if v!='A':
                    path = root/('fail'+v)
                    path.mkdir()
                    result['collision'][v] = collision(path,binary,v,cpus,origin.server_port)
        finally:
            origin.release.set()
            origin.shutdown()
            thread.join(timeout=1)
    return dict(result,elapsed_s=time.monotonic()-start)
