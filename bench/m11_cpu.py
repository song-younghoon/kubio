"""M11 Linux CPU selection and host-wide per-logical-CPU accounting."""
import os
from pathlib import Path


CPU = Path('/sys/devices/system/cpu')
CGROUP = Path('/sys/fs/cgroup')
PROC = Path('/proc')
FIELDS = ('user', 'nice', 'system', 'idle', 'iowait', 'irq', 'softirq', 'steal')


def _expand(text):
    cpus = set()
    for part in text.split(','):
        lo, dash, hi = part.partition('-')
        first, last = int(lo), int(hi if dash else lo)
        if first < 0 or last < first:
            raise ValueError('invalid CPU list')
        cpus.update(range(first, last + 1))
    return cpus


def limits(pid):
    """Record the scope and every ancestor, even where cpuset isn't delegated."""
    line = (PROC/str(int(pid))/'cgroup').read_text().strip()
    path = Path(line.removeprefix('0::/'))
    if not line.startswith('0::/') or path.is_absolute() or '..' in path.parts:
        raise ValueError('expected unified cgroup v2')
    directory = CGROUP/path
    lineage, quotas = [], []
    effective = None
    while True:
        item = {'path': '/' + '/'.join(directory.relative_to(CGROUP).parts)}
        for key in ('cpu.max', 'cpuset.cpus.effective'):
            try:
                item[key] = (directory/key).read_text().strip()
            except FileNotFoundError:
                item[key] = None
        if item['cpu.max']:
            quota, period = item['cpu.max'].split()
            if quota != 'max':
                quotas.append(int(quota)/int(period))
        if effective is None and item['cpuset.cpus.effective']:
            effective = sorted(_expand(item['cpuset.cpus.effective']))
        lineage.append(item)
        if directory == CGROUP:
            break
        directory = directory.parent
    return dict(lineage=lineage, cpuset_effective=effective, quota_cpus=min(quotas, default=None))


def _placement(allowed, siblings):
    """Keep the M10 split over six physical cores, even with sparse CPU IDs."""
    groups = {}
    for cpu in sorted(allowed):
        family = frozenset(_expand(siblings[str(cpu)]))
        if cpu not in family or any(_expand(siblings[str(i)]) != family for i in family & allowed):
            raise ValueError('inconsistent SMT topology')
        groups.setdefault(family, []).append(cpu)
    cores = list(groups.values())
    paired = [c for c in cores if len(c) >= 2]
    if len(cores) < 6 or len(paired) < 2:
        raise ValueError('M10 layout requires six allowed physical cores, two with SMT for the client')
    # Give P and Q the earliest allowed IDs while reserving two client pairs.
    product = []
    for core in cores:
        if len(core) >= 2:
            if len(paired) == 2:
                continue
            paired.remove(core)
        product.append(core)
        if len(product) == 2:
            break
    client = paired[:2]
    origin = [c[0] for c in cores if c not in product + client][:2]
    return dict(product=[c[0] for c in product], origin=origin[::-1],
                client=sorted(i for c in client for i in c[:2]))


def topology():
    allowed = os.sched_getaffinity(0)
    group = limits(os.getpid())
    if group['cpuset_effective'] is not None and not allowed.issubset(group['cpuset_effective']):
        raise ValueError('affinity outside effective cpuset')
    siblings, cores = {}, {}
    for cpu in sorted(allowed):
        base = CPU/f'cpu{cpu}'/'topology'
        siblings[str(cpu)] = (base/'thread_siblings_list').read_text().strip()
        cores[str(cpu)] = {k:int((base/k).read_text()) for k in ('physical_package_id', 'core_id')}
    placement = _placement(allowed, siblings)
    physical = {(cores[str(i)]['physical_package_id'], cores[str(i)]['core_id'])
                for cpus in placement.values() for i in cpus}
    if len(physical) != 6:
        raise ValueError('package/core IDs disagree with SMT split')
    return dict(**placement, allowed=sorted(allowed), siblings=siblings, cores=cores, cgroup=group,
                tick_hz=os.sysconf('SC_CLK_TCK'), tick_fields=list(FIELDS),
                tick_scope='/proc/stat host including other processes', role_per_cpu=None)


def ticks(cpus):
    """Read one host snapshot. Guest ticks are already charged to user/nice."""
    wanted = {str(i) for i in cpus}
    snapshot = {}
    with (PROC/'stat').open() as handle:
        for line in handle:
            if not line.startswith('cpu'):
                break
            label, *fields = line.split()
            cpu = label[3:]
            if cpu in wanted:
                snapshot[cpu] = list(map(int, fields[:len(FIELDS)]))
    if not wanted or snapshot.keys() != wanted:
        raise ValueError('missing CPU ticks')
    return snapshot


def usage(first, last):
    """Percent non-idle, including IRQ, softirq and time stolen by a hypervisor."""
    if not first or first.keys() != last.keys():
        raise ValueError('inconsistent CPU snapshots')
    result = {}
    for cpu, start in first.items():
        delta = [b-a for a,b in zip(start, last[cpu], strict=True)]
        if len(delta) != len(FIELDS) or min(delta) < 0 or sum(delta) <= 0:
            raise ValueError(f'invalid CPU {cpu} tick delta')
        idle = delta[3] + delta[4]
        result[cpu] = 100 * (sum(delta) - idle) / sum(delta)
    return result
