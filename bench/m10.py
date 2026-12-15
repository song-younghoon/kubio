"""Linux loopback placement diagnostic. One origin, one synchronized generator, isolated product scopes."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import select
import signal
import sys
import tempfile
import time

from experiment import checkpoint, digest, exclusive, passed, restore, stamp
import m8
from m8_server import IP, observe, parity, ports, process, ready, secure, stats
from m9 import local_config
from m10_resources import Monitor
import products


def plan(phase):
    def job(variant, case='closed', pair='diagnostic', sockets=0, workers=False):
        return dict(variant=variant, case=case, pair=pair, connections=sockets, workers=workers)

    if phase == 'smoke':
        return [job('A'), job('B', 'rate', workers=True), job('A', 'h2', sockets=4, workers=True),
                job('nginx16', 'h2', sockets=4)]
    if phase == 'pool':
        return [dict(entry, variant='shared' if entry['variant']=='A' else 'split')
                for entry in plan('primary')]
    if phase == 'primary':
        # Both independent A runs precede both scored orders. No instrumentation in these 12 rows.
        return ([job(v, case, order) for order in ('AA', 'AB', 'BA')
                 for case in ('closed', 'rate') for v in order]
                + [job(v, case, workers=True) for case in ('closed','rate') for v in 'AB'])
    if phase == 'h2':
        scored = [job(v, 'h2', str(rep), count) for rep in (1,2)
                  for count in (1,4)[::(-1)**(rep-1)]
                  for v in ('A','nginx16','nginx32')[::(-1)**(rep-1)]]
        return scored + [job('A','h2','diag'+str(rep),count,True) for rep in (1,2) for count in (1,4)]
    if phase == 'profile':
        return [job(v, pair=order) for order, variants in [('AB',('A','local')), ('BA',('local','A'))]
                for v in variants]
    raise ValueError(phase)


def server_config(template, variant):
    if variant == 'local':
        return local_config(template)
    if variant.startswith('nginx'):
        assert template.count('keepalive 16;') == 1
        return template.replace('keepalive 16;', 'keepalive '+variant[5:]+';')
    n = 2 if variant == 'B' else 1
    assert template.count('max_idle = 32') == template.count('[upstream.api]') == 1
    return template.replace('[upstream.api]', f'''[server.limits]
connections = {2048//n}
requests = {2048//n}
log_buffer = {1024//n}

[upstream.api]''').replace('max_idle = 32', f'''max_idle = {32//n}
max_in_flight = {128//n}
max_queue = 0''')


def preflight(folder, phase):
    cfg = dict(phase='compare', cases=['a1'], servers=['kubio','nginx'],
               backend='rust', backend_cpus=[2], rate=0, repeat=1)
    meta, bins = m8.preflight(cfg, folder)
    if not meta['scope']:
        raise RuntimeError('need dedicated cgroup v2 scopes')
    root = m8.work()
    bins['driver'] = root/'m10load'
    files = ['m10.py', 'm10_resources.py', 'm10load/main.go', 'm9.py']
    if phase == 'profile':
        files += ['m8_profile.py','m8_alloc.c','tls_profile.py','tls_profile.c']
    else:
        bins['workers'] = root/'workers'
        files += ['m10_workers.patch', 'build_m10_workers.sh']
    if phase == 'pool':
        bins['pools'] = root/'pools'
        bins['pools-workers'] = root/'pools-workers'
        files += ['build_m10_pool.sh','m10_pool.patch','m10_picks.patch']
    for name in files:
        meta['inputs'][name] = digest(m8.HERE/name)
    for key, path in bins.items():
        meta['executable'][key] = dict(bytes=path.stat().st_size, sha256=digest(path))
    meta['driver'] = 'driver'
    meta['cpu_sets']['B'] = [[i] for i in m8.PROXY]
    meta['max_kib']['servers_combined'] = meta['max_kib']['product']
    assert digest(root/'baseline') == meta['executable']['kubio']['sha256']
    return meta, bins


def diff(before, after):
    return {key: after[key]-before[key] for key in ('calls','h1','connections')}


def nginx_owners(master, port, peers):
    """While sockets are still open, match accepted loopback endpoints to worker FDs."""
    proc = Path('/proc')/str(master)
    children = (proc/'task'/str(master)/'children').read_text().split()
    assert len(children) == 2
    inodes = {}
    for line in (proc/'net/tcp').read_text().splitlines()[1:]:
        fields = line.split()
        if fields[3] == '01' and fields[1] == f'0100007F:{port:04X}':
            addr, remote = fields[2].split(':')
            if addr == '0100007F' and int(remote,16) in peers:
                inodes[f'socket:[{fields[9]}]'] = int(remote,16)
    result = {child:[] for child in children}
    for child in children:
        for fd in (Path('/proc')/child/'fd').iterdir():
            try:
                remote = inodes.get(os.readlink(fd))
            except FileNotFoundError:
                continue
            if remote:
                result[child].append(remote)
    assert sorted(p for values in result.values() for p in values) == sorted(peers)
    return result


def load(folder, row, cfg, driver, targets, servers, backend, origin):
    job = row['job']
    h2 = job['case'] == 'h2'
    rate = 12000 if job['case']=='rate' else 0
    cmd = [driver,'-ports',','.join(map(str,targets)), '-warmup', '1s', '-duration',str(cfg['duration'])+'s',
           '-rate',str(rate)]
    if h2:
        cmd.extend(['-h2-conns',str(job['connections']),'-ca',m8.work()/'m8-certs/ca.pem'])
    # Give the existing process supervisor a two-message control channel without changing M8.
    fifo = folder/'commands'
    os.mkfifo(fifo, mode=0o600)
    initial = stats(origin)
    with fifo.open('rb+', buffering=0) as signals, process(
            ['bash','-c','exec "$@" < commands','driver',*cmd], folder, m8.CLIENT, True) as client:
        def receive(event):
            line = client.stdout.readline()
            if not line:
                raise RuntimeError((folder/'server.log').read_text(errors='replace')[-1200:])
            info = json.loads(line)
            if info['event'] != event:
                raise ValueError(info)
            return info

        row['warmup'] = warm = receive('ready')
        row['client_info'] = observe(client.pid, m8.CLIENT, True)
        assert Path(f'/proc/{client.pid}/exe').resolve() == driver
        local = job['variant']=='local'
        monitor = Monitor(dict(servers=[p.pid for p in servers], client=[client.pid],
                               origin=[] if local else [backend.pid]), client)
        try:
            monitor.start()
            before = stats(origin)
            row['warmup_origin'] = diff(initial, before)
            monitor.begin()
            sent = time.monotonic_ns()
            signals.write(b'go\n')
            done = receive('done')
            received = time.monotonic_ns()
            monitor.end()
            row['window_ns'] = dict(elapsed=done['elapsed_ns'], external=received-sent)
            row['metrics'] = m = receive('result')
            row['resources'] = resources = monitor.finish()
        finally:
            monitor.close()
        row['upstream'] = upstream = diff(before, stats(origin))
        if job['variant'].startswith('nginx'):
            peers = {s['client_port'] for s in m['sockets']}
            row['nginx_workers'] = nginx_owners(servers[0].pid, targets[0], peers)
        signals.write(b'stop\n')
        assert client.wait(timeout=2) == 0
    for stats_key, traffic in [('warmup_origin',warm), ('upstream',m)]:
        u = row[stats_key]
        assert u['calls'] == u['h1']
        assert 0 == u['calls'] if local else traffic['ok'] <= u['calls'] <= traffic['ok']+traffic['errors']
    assert (not rate or m['ok']+m['errors']+m['missed']==rate*cfg['duration'])
    assert m['ok'] and m['errors'] < .05*m['ok'] and m['reused'] > 0
    row['cpu_us_per_ok'] = sum(server['cpu_s'] for server in resources['servers'])*1e6/m['ok']
    row['slo'] = passed(m,rate*cfg['duration']) if rate else None


def sample(folder, row, cfg, bins, backend, origin, endpoints, sampler):
    job = row['job']
    variant = job['variant']
    name = 'nginx' if variant.startswith('nginx') else 'kubio'
    binary = 'workers' if job['workers'] else name
    if cfg['phase']=='pool':
        binary = 'pools-workers' if job['workers'] else 'pools'
    placements = [[cpu] for cpu in m8.PROXY] if variant=='B' else [m8.PROXY]
    row['binary'] = binary
    row['instances'] = instances = []
    certs = m8.work()/'m8-certs'
    procs, targets, paths = [], [], []
    with ExitStack() as stack:
        for i, cpus in enumerate(placements):
            path = folder/str(i)
            path.mkdir()
            paths.append(path)
            http, tls = endpoints[2*i:2*i+2]
            command = products.configure(name,path,http,tls,f'{IP}:{origin}',certs)
            command[0] = bins[binary]
            conf = path/('nginx.conf' if name=='nginx' else 'kubio.toml')
            text = server_config(conf.read_text(),variant)
            conf.write_text(text)
            instance = dict(http=http, tls=tls, config=text, sha256=digest(conf))
            instances.append(instance)
            if cfg['phase']=='pool':
                instance['pool_count'] = 2 if variant=='split' else 1
                command = ['env',f"KUBIO_DIAG_POOLS={instance['pool_count']}",*command]
            if sampler:
                sampler.raw = path/'sample.pc'
                command = sampler.wrap(command)
            proc = stack.enter_context(process(command,path,cpus,True,name=='nginx'))
            procs.append(proc)
            ready(proc,http)
            instance['process'] = observe(proc.pid,cpus,True)
            if variant != 'local':
                instance['parity'] = parity(http,origin)
                instance['secure'] = secure(tls,certs)
            targets.append(tls if job['case']=='h2' else http)
        if len(targets)==1 and job['case']!='h2':
            targets *= 2
        row['targets'] = targets
        load(folder,row,cfg,bins['driver'],targets,procs,backend,origin)
    if job['workers']:
        for path, instance, cpus in zip(paths,instances,placements,strict=True):
            instance['runtime'] = runtime = json.loads((path/'workers.json').read_text())
            assert runtime['num_workers'] == len(cpus)
    if sampler:
        row['profile'] = sampler.read()


def run(cfg, out):
    start = time.monotonic()
    data = restore(out, dict(schema='m10', cfg=cfg, complete=False, command=sys.argv[1:]),False)
    def save():
        data.update(elapsed_s=time.monotonic()-start, updated=stamp())
        checkpoint(out,data)
    with exclusive():
        previous = signal.signal(signal.SIGALRM,m8.expire)
        signal.setitimer(signal.ITIMER_REAL, cfg['budget_s']-4-(time.monotonic()-start))
        try:
            with tempfile.TemporaryDirectory(dir=m8.work(),prefix='m') as tmp:
                root = Path(tmp)
                meta, bins = preflight(root,cfg['phase'])
                data['meta'] = meta
                sampler = None
                if cfg['phase']=='profile':
                    from m8_profile import ProxyProfile
                    sampler = ProxyProfile(root,bins['kubio'],m8.work()/'baseline.map')
                    meta['sampling'] = sampler.metadata
                with process([bins['rust']],root,m8.ORIGIN,True) as backend:
                    if not select.select([backend.stdout],[],[],3)[0]:
                        raise TimeoutError('Rust origin')
                    addr = backend.stdout.readline().decode().strip()
                    assert addr.startswith(IP+':')
                    data['origin'] = dict(addr=addr, pid=backend.pid, info=observe(backend.pid,m8.ORIGIN,True))
                    endpoints = ports(4)
                    for job in plan(cfg['phase']):
                        row = data['pending'] = dict(job=job,started=stamp())
                        save()
                        with tempfile.TemporaryDirectory(dir=root,prefix='r') as trial:
                            sample(Path(trial),row,cfg,bins,backend,int(addr.split(':')[1]),endpoints,sampler)
                        row['finished'] = stamp()
                        data['rows'].append(data.pop('pending'))
                        save()
                        m = row['metrics']
                        print(*job.values(),round(m['rps']),round(row['cpu_us_per_ok'],3),m['p99_ms'],
                              m['errors'],m['missed'],flush=True)
            data['complete'] = True
        except BaseException as exc:
            data['error'] = repr(exc)
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL,0)
            signal.signal(signal.SIGALRM,previous)
            save()
            print('elapsed',round(data['elapsed_s'],3),flush=True)


def config(phase):
    smoke = phase=='smoke'
    duration = 1 if smoke else 5
    count = len(plan(phase))
    estimate = count*(1+duration+2)+10
    return dict(phase=phase,warmup=1,duration=duration,estimate_s=estimate,budget_s=30 if smoke else 180)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__,allow_abbrev=False)
    p.add_argument('--phase',choices=['smoke','primary','profile','h2','pool'],default='primary')
    p.add_argument('--output',type=Path)
    p.add_argument('--dry-run',action='store_true')
    a=p.parse_args()
    c=config(a.phase)
    print(len(plan(a.phase)), 'windows, startup and cleanup included', c, flush=True)
    if c['estimate_s']>c['budget_s']:
        p.error('over budget')
    if a.dry_run:
        for entry in plan(a.phase):
            print(*entry.values())
    elif a.output:
        run(c,a.output)
    else:
        p.error('choose new --output')
