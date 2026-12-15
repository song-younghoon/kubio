"""Unscored HTTP/1.1 controls, instrumented diagnostics and origin sensitivity."""
import argparse
import json
from pathlib import Path
import signal
import sys
import tempfile
import time

from experiment import checkpoint, digest, exclusive, restore, stamp
import m8
from m8_profile import ProxyProfile
from m8_server import observe, ports, process, ready
from plan import RESERVE
import products

ORIGIN_SMT = m8.ORIGIN + [11, 10]


def jobs(smoke):
    for rep in range(1 if smoke else 2):
        def job(kind, concurrency, product='kubio', cores=2):
            return dict(kind=kind, concurrency=concurrency, product=product, case='a1',
                        backend='rust', backend_cpus=cores, repeat=rep, rate=0)
        if smoke:
            yield job('local', 1, cores=0)
            yield job('profile', 32)
            yield job('capacity', 32, 'nginx', 4)
            return
        for c in (1, 32)[::(-1)**rep]:
            for label in ('A1', 'A2')[::(-1)**rep]:
                yield job(label, c)
            yield job('local', c, cores=0)
            yield job('profile', c)
        for cores in (2, 4)[::(-1)**rep]:
            for product in ('direct', 'nginx'):
                yield job('capacity', 32, product, cores)


def local_config(template):
    server, rest = template.split('[upstream.api]')
    _, site = rest.split('[[site]]')
    action = 'upstream = "api"'
    if site.count(action) != 1:
        raise ValueError('unexpected Kubio route')
    return server + '[[site]]' + site.replace(action, 'respond = {status=200,body="' + m8.DATA.decode() + '"}')


def local(folder, cfg, row, bins, scoped):
    http, tls = ports(2)
    cmd = products.configure('kubio', folder, http, tls, '127.0.0.1:19999', m8.work()/'m8-certs')
    path = folder/'kubio.toml'
    path.write_text(local_config(path.read_text()))
    row['configs'] = {path.name:digest(path)}
    with process(cmd, folder, m8.PROXY, scoped) as proc:
        ready(proc, http)
        row['product_info'] = observe(proc.pid, m8.PROXY, scoped)
        m8.load(folder, cfg, row, bins, http, proc.pid, proc.pid, None, scoped)


def check_diagnostics(row):
    d, origin = row['diagnostics'], row['origin_lifetime']
    assert d['client_requests'] == origin['calls'] == origin['h1']
    # The origin counts a socket only on its first data request.
    assert origin['connections'] <= d['dial_successes'] <= d['dial_attempts']
    # A queued request can select repeatedly, including after notifications.
    assert d['slot_select'] >= d['slot_immediate'] + d['slot_queued'] + d['slot_rejected']
    assert d['slot_queued'] == d['slot_wait_ok'] + d['slot_wait_failed']
    assert len(d['workers']) == 2 and row['profile']['text_samples']


def sample(folder, cfg, row, bins, scoped, sampler):
    kind = row['job']['kind']
    if kind == 'local':
        local(folder, cfg, row, bins, scoped)
    else:
        profile = kind == 'profile'
        actual = dict(bins, kubio=m8.work()/'diag') if profile else bins
        m8.execute(folder, cfg, row, actual, scoped, sampler if profile else None, origin_set=ORIGIN_SMT)
        if profile:
            row['diagnostics'] = json.loads((folder/'diag.json').read_text())
            check_diagnostics(row)
    assert row['metrics']['errors'] == row['metrics']['missed'] == 0


def cycle(out, cfg, plan):
    start = time.monotonic()
    data = restore(out, dict(schema='m9-controls', cfg=cfg, command=sys.argv[1:], complete=False), False)

    def save():
        data.update(elapsed_s=time.monotonic()-start, updated=stamp())
        checkpoint(out, data)

    with exclusive():
        previous = signal.signal(signal.SIGALRM, m8.expire)
        signal.setitimer(signal.ITIMER_REAL, cfg['time_budget'] - RESERVE - (time.monotonic()-start))
        try:
            with tempfile.TemporaryDirectory(dir=m8.work(), prefix='m') as tmp:
                folder = Path(tmp)
                meta, bins = m8.preflight(cfg, folder)
                data['meta'] = meta
                for a, b in zip(m8.ORIGIN, ORIGIN_SMT[2:]):
                    assert meta['siblings'][str(a)] == meta['siblings'][str(b)]
                meta['cpu_sets']['origin_smt'] = ORIGIN_SMT
                meta['concurrency'] = sorted({job['concurrency'] for job in plan})
                template = meta['templates']['kubio']['kubio.toml']
                meta['templates']['local'] = {'kubio.toml':local_config(template)}
                for name in ('m9.py','m9_instrument.patch','build_m9_diag.sh','m8_profile.py',
                             'tls_profile.py','tls_profile.c','m8_alloc.c'):
                    meta['inputs'][name] = digest(m8.HERE/name)
                diag = m8.work()/'diag'
                meta['executable']['diag'] = dict(bytes=diag.stat().st_size, sha256=digest(diag))
                assert digest(m8.work()/'baseline') == meta['executable']['kubio']['sha256']
                sampler = ProxyProfile(folder, diag, m8.work()/'diag.map')
                meta['sampling'] = sampler.metadata
                for job in plan:
                    row = data['pending'] = dict(job=job, started=stamp())
                    save()
                    with tempfile.TemporaryDirectory(dir=m8.work(), prefix='s') as trial:
                        sample(Path(trial), cfg, row, bins, meta['scope'], sampler)
                    row['finished'] = stamp()
                    data['rows'].append(data.pop('pending'))
                    print(*job.values(), round(row['metrics']['rps']), flush=True)
                    save()
            data['complete'] = True
        except BaseException as error:
            data['error'] = repr(error)
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
            save()
            print('elapsed', round(data['elapsed_s'], 3), flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument('--smoke', action='store_true')
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--output', type=Path)
    args = p.parse_args()
    plan = list(jobs(args.smoke))
    cfg = dict(profile='smoke' if args.smoke else 'quick', phase='compare', servers=['kubio','nginx'],
               cases=['a1'], backend='rust', backend_cpus=[2,4], warmup=1, duration=1 if args.smoke else 5,
               repeat=1 if args.smoke else 2, rate=0, time_budget=30 if args.smoke else 180)
    estimated = len(plan)*(cfg['warmup'] + cfg['duration'] + 1) + 6 + RESERVE
    print(len(plan), 'jobs, estimated with overhead', estimated, 's, cap', cfg['time_budget'], flush=True)
    if estimated > cfg['time_budget']:
        p.error('over budget')
    if args.dry_run:
        for task in plan:
            print(*task.values())
    else:
        cycle(args.output, cfg, plan)
