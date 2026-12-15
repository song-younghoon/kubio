"""Linux-only accounting for isolated m8_server.process scopes in M10.

CPU includes every process in the scope. Thread samples describe OS scheduling,
not Tokio task counts. Memory/FD peaks are the maxima of simultaneous sums.
"""
import os
from pathlib import Path
import re
import threading
import time


LIMITS = dict(servers=262144, origin=262144, client=524288)  # KiB per role
PROC = Path('/proc')
CGROUP = Path('/sys/fs/cgroup')


def _scope(pid):
    line = (PROC/str(pid)/'cgroup').read_text().strip()
    path = Path(line.removeprefix('0::/'))
    if (not line.startswith('0::/') or path.is_absolute() or '..' in path.parts
            or not re.fullmatch(r'kubio-m8-[0-9a-f]{32}\.scope', path.name)):
        raise ValueError(f'PID {pid} is outside the private benchmark scopes')
    return CGROUP/path


def _stat(path):
    # Fields 3 onward. A thread name can contain spaces or parentheses.
    return (path/'stat').read_text().rsplit(')', 1)[1].split()


def _members(scope):
    return {int(p):int(_stat(PROC/p)[19]) for p in (scope/'cgroup.procs').read_text().split()}


def _cpu(scope):
    fields = dict(line.split() for line in (scope/'cpu.stat').read_text().splitlines())
    return dict(user=int(fields['user_usec']), system=int(fields['system_usec']),
                usage=int(fields['usage_usec']), at=time.monotonic_ns())


def _cpu_delta(before, after):
    us = {k:after[k]-before[k] for k in ('user','system','usage')}
    if min(us.values()) < 0 or after['at'] <= before['at']:
        raise ValueError('nonmonotonic scope accounting')
    return dict(user_s=us['user']/1e6, system_s=us['system']/1e6, usage_s=us['usage']/1e6,
                cpu_s=(us['user']+us['system'])/1e6, begin_ns=before['at'], end_ns=after['at'])


def _threads(members):
    result = {}
    for pid in members:
        for task in (PROC/str(pid)/'task').iterdir():
            try:
                fields = _stat(task)
                tid = int(task.name)
                runtime, waiting, slices = map(int, (task/'schedstat').read_text().split())
                sched = dict(line.strip().split(' : ', 1) for line in (task/'sched').read_text().splitlines()
                             if ' : ' in line)
                sched = {k.strip():int(v) for k,v in sched.items()
                         if k.strip() in ('se.nr_migrations','nr_voluntary_switches','nr_involuntary_switches')}
                result[tid] = dict(pid=pid, name=(task/'comm').read_text().strip(), start=int(fields[19]),
                                   cpu=int(fields[36]), affinity=sorted(os.sched_getaffinity(tid)),
                                   runtime_ns=runtime, runqueue_ns=waiting, slices=slices,
                                   migrations=sched.get('se.nr_migrations'),
                                   voluntary_switches=sched.get('nr_voluntary_switches'),
                                   involuntary_switches=sched.get('nr_involuntary_switches'))
            except (FileNotFoundError, ProcessLookupError):
                # The runtime may create or retire a blocking thread between reads.
                continue
    return result


def _thread_delta(before, after):
    threads = []
    for tid in sorted(before.keys() & after.keys()):
        a, b = before[tid], after[tid]
        if (a['pid'], a['start']) != (b['pid'], b['start']):
            continue
        row = dict(tid=tid, pid=b['pid'], name=b['name'], cpu_before=a['cpu'], cpu_after=b['cpu'],
                   affinity_before=a['affinity'], affinity_after=b['affinity'])
        for key in ('runtime_ns','runqueue_ns','slices','migrations','voluntary_switches','involuntary_switches'):
            row[key] = None if a[key] is None or b[key] is None else b[key]-a[key]
        threads.append(row)
    return dict(threads=threads, threads_started=len(after)-len(threads),
                threads_exited=len(before)-len(threads))


def _memory(scope, members):
    if _members(scope) != members:
        raise RuntimeError(f'process replacement in {scope.name}')
    rss = fds = pss = 0
    for pid in members:
        proc = PROC/str(pid)
        fds += len(os.listdir(proc/'fd'))
        try:
            values = {s.split()[0]:int(s.split()[1]) for s in (proc/'smaps_rollup').read_text().splitlines()
                      if s.startswith(('Rss:', 'Pss:'))}
            rss += values['Rss:']
            if pss is not None:
                pss += values['Pss:']
        except PermissionError:
            rss += int(_stat(proc)[21])*os.sysconf('SC_PAGE_SIZE')//1024
            pss = None
    return dict(memory_kib=(int((scope/'memory.current').read_text())+1023)//1024,
                rss_kib=rss, pss_kib=pss, fds=fds)


def _update(peak, values):
    for key in ('memory_kib','rss_kib','pss_kib','fds'):
        counts = [sample[key] for sample in values]
        prev = peak.get(key, 0)
        peak[key] = None if prev is None or None in counts else max(prev, sum(counts))


class Monitor:
    """Run start, begin, end, finish with the monitored processes alive. Always close."""
    def __init__(self, roles, client):
        if (set(roles) != set(LIMITS) or len(roles['client']) != 1 or not roles['servers']
                or len(roles['origin']) > 1):
            raise ValueError('expected servers, optional origin and one client')
        self.roles = roles
        self.client = roles['client'][0]
        if self.client != client.pid:
            raise ValueError('wrong generator process')
        self.terminate = client.terminate
        self.scopes = {pid:_scope(pid) for group in roles.values() for pid in group}
        if len(set(self.scopes.values())) != sum(map(len, roles.values())):
            raise ValueError('every root PID needs a separate scope')
        if int(_stat(PROC/str(self.client))[1]) != os.getpid():
            raise ValueError('load generator must be our child')
        self.members = {p:_members(g) for p,g in self.scopes.items()}
        if any(pid not in group for pid,group in self.members.items()):
            raise ValueError('root PID missing from scope')
        self.peaks = {pid:{} for pid in self.scopes}
        self.total = {role:{} for role in roles}
        self.samples = 0
        self.error = None
        self.stop = threading.Event()
        self.worker = threading.Thread(target=self._loop, daemon=True)

    def _sample(self):
        for role, group in self.roles.items():
            values = [_memory(self.scopes[p], self.members[p]) for p in group]
            for pid, value in zip(group, values):
                _update(self.peaks[pid], [value])
            _update(self.total[role], values)
            if self.total[role]['memory_kib'] > LIMITS[role]:
                raise RuntimeError(f'{role} exceeded {LIMITS[role]} KiB')
        self.samples += 1

    def _loop(self):
        try:
            while not self.stop.wait(.2):
                self._sample()
        except Exception as err:
            self.error = err
            try:
                self.terminate()
            except ProcessLookupError:
                pass

    def start(self):
        self._sample()
        self.worker.start()

    def begin(self):
        if self.error:
            raise self.error
        self.tasks = {p:_threads(m) for p,m in self.members.items()}
        self.first = {p:_cpu(g) for p,g in self.scopes.items()}

    def end(self):
        self.last = {p:_cpu(g) for p,g in self.scopes.items()}
        self.scheduling = {p:_thread_delta(self.tasks[p], _threads(m)) for p,m in self.members.items()}

    def close(self):
        self.stop.set()
        if self.worker.ident is not None:
            self.worker.join()

    def finish(self):
        self.close()
        if self.error:
            raise self.error
        self._sample()
        result = dict(peak=self.total)
        for role, group in self.roles.items():
            result[role] = []
            for pid in group:
                scope = self.scopes[pid]
                lifetime = (int((scope/'memory.peak').read_text())+1023)//1024
                result[role].append(dict(pid=pid, cgroup=str(scope), samples=self.samples,
                                         processes=len(self.members[pid]), members=sorted(self.members[pid]),
                                         lifetime_peak_memory_kib=lifetime, churn=False,
                                         **{'peak_'+k:v for k,v in self.peaks[pid].items()},
                                         **_cpu_delta(self.first[pid], self.last[pid]),
                                         **self.scheduling[pid]))
        return result
