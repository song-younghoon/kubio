"""Supplementary L1. Release partial responses, close all sockets, observe allocator retention."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import select
import tempfile
import time

from experiment import checkpoint, digest, exclusive
from m8 import HERE, PROXY, work
from m8_report import require
from m8_server import ports, process
from m12 import status
from m14_gate import Gate
from m16_gate import config, finish, origin_server
from m17_drain import memory, until
from m17_report import read


async def trial(folder, binary, library, port, row):
    folder.mkdir()
    gate = Gate()
    async with origin_server(gate) as origin:
        path = folder/'kubio.toml'
        path.write_text(config(port,origin))
        row.update(config=path.read_text(), points=[], sha256=digest(binary))
        control = folder/'.kubio/kubio.toml.sock'
        pipe = folder/'probe.fifo'
        os.mkfifo(pipe,0o600)
        cmd = ['env','LD_PRELOAD='+str(library),binary,'run','-c',path]
        with process(cmd,folder,PROXY,False) as p, pipe.open('r+b',buffering=0) as fifo:
            await until(control.is_socket)
            require(digest(Path(f'/proc/{p.pid}/exe'))==row['sha256'],'wrong binary')
            async def sample(label,command=b's'):
                await until(lambda: status(folder)['connections']==0)
                await asyncio.sleep(.01)
                metrics = status(folder)
                require(metrics['active_requests']==metrics['connections']==metrics['rejected_total']==0,
                        'pending transfer')
                fifo.write(command)
                require(select.select([p.stdout],[],[],.2)[0],'missing observer')
                line = p.stdout.readline().split()
                require(line[0]==b'heap','probe output')
                used,free,mapped,trim = map(int,line[1:])
                row['points'].append(dict(label=label,used=used,free=free,mapped=mapped,
                                          trim=trim,status=metrics,**memory(p.pid)))
            await sample('start')
            for i in range(1,9):
                jobs = await gate.batch([port]*128)
                await asyncio.gather(*(j.prefix() for j in jobs[:8]))
                for j in jobs[:8]:
                    j.abort()
                require(await finish(jobs[8:])==120,'incomplete')
                await until(lambda: status(folder)['active_requests']==0)
                for j in jobs[:8]:
                    j.peer().close()
                await sample(str(i))
            await sample('trim',b't')
            fifo.write(b'q')
        row.update(entries=gate.entries,errors=gate.errors,exit=p.returncode,removed=not control.exists())
        require(row['entries']==1024 and not gate.errors and p.returncode==0 and row['removed'],'teardown')


def run(out,dry):
    start = time.monotonic()
    lib = work()/'heap.so'
    bins = {a:work()/(a+'18') for a in 'AX'}
    plan = dict(budget_s=6,previous_l1_s=16.655,setup_s=1,rounds_s=3,cleanup_s=1,kill_s=1,
                warmup_s=0,score_s=0,rounds=8,partial=8,closed=120,library=digest(lib),
                inputs={k:digest(HERE/k) for k in ('m18_heap.c','m18_heap.py')},
                binaries={a:digest(path) for a,path in bins.items()},follow=digest(out.with_name('follow.json')))
    name = out.with_name('heap-plan.json')
    require(not out.exists(),'fresh output')
    if dry:
        with name.open('x') as f:
            print(json.dumps(plan,indent=2),file=f)
        print('L1 allocation and cancellation estimate 6s including cleanup')
        return
    require(plan==read(name),'plan drift')
    result = dict(plan=plan,complete=False)
    async def paired(root):
        for (arm,path),port in zip(bins.items(),ports(2),strict=True):
            result[arm] = {}
            await trial(root/arm,path,lib,port,result[arm])
    with exclusive(), tempfile.TemporaryDirectory(dir=work()) as tmp:
        try:
            asyncio.run(asyncio.wait_for(paired(Path(tmp)),4))
            result['complete'] = True
        finally:
            result['elapsed_s'] = time.monotonic()-start
            checkpoint(out,result)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('out',type=Path)
    parser.add_argument('--dry-run',action='store_true')
    args = parser.parse_args()
    run(args.out,args.dry_run)
