"""M11 Linux TID pinning. Only change verified Tokio workers of our own child."""
import json
import os
from pathlib import Path
import re
import time

from m10_resources import PROC, _members, _scope, _stat
from m8_report import require


def _layout(cpus, masks):
    pair = sorted(cpus)
    targets = [sorted(m) for m in masks]
    require(len(pair) == 2 and len(set(pair)) == 2 and
            all(type(n) is int and n >= 0 for n in pair), 'invalid product CPUs')
    require(len(targets) in (1, 2) and all(type(n) is int for m in targets for n in m),
            'invalid worker count or CPU')
    if targets != [pair] * len(targets):
        require(all(len(m) == 1 and m[0] in pair for m in targets) and
                len({m[0] for m in targets}) == len(targets), 'invalid worker placement')
    return pair, targets


def _identity(current, pid, pair, count, previous=None):
    """Check Tokio's worker index -> Rust ID -> start-hook TID mapping."""
    require(current['pid'] == pid and current['num_workers'] == count and
            len(current['workers']) == count, 'wrong process or worker count')
    require(type(current['seq']) is int and current['seq'] >= 0 and
            current['num_blocking_threads'] >= 0, 'invalid runtime counters')
    if previous is not None:
        require(previous['workers'] == current['workers'], 'Tokio worker replacement')
        require(previous['seq'] <= current['seq'] and
                (previous['seq'] != current['seq'] or previous == current), 'stale runtime identity')
        for key in ('started', 'stopped'):
            require(previous[key] == current[key][:len(previous[key])], 'thread history changed')

    # The kernel prints exactly two consecutive CPUs as a range.
    p, q = pair
    cpu_list = f'{p}-{q}' if q == p + 1 else f'{p},{q}'
    started = {}
    for event in current['started']:
        rid, tid = event['rust_id'], event['tid']
        require(re.fullmatch(r'ThreadId\([0-9]+\)', rid) and rid not in started and
                type(tid) is int and tid > 0 and tid != pid and tid not in started.values(),
                'ambiguous thread identity')
        require(event['allowed'].strip() == cpu_list, 'inherited unexpected CPU mask')
        started[rid] = tid
    stopped = set(current['stopped'])
    require(len(current['stopped']) == len(stopped) and stopped <= started.keys(), 'unknown stopped thread')
    tids = []
    for i, worker in enumerate(current['workers']):
        rid, tid = worker['rust_id'], worker['tid']
        require(i == worker['index'] and started.get(rid) == tid and rid not in stopped and
                type(tid) is int and tid not in tids, 'missing or ambiguous execution worker')
        tids.append(tid)
    return tids


def _snapshot(sample, pid, pair, masks, first=None, previous=None):
    tids = _identity(sample['identity'], pid, pair, len(masks),
                     previous and previous['identity'])
    owners = dict(zip(tids, masks, strict=True))
    starts = {}
    for thread in sample['threads']:
        tid = thread['tid']
        require(tid not in starts and thread['start'] > 0, 'ambiguous Linux thread')
        starts[tid] = thread['start']
        expected = pair if first is None else owners.get(tid, pair)
        require(thread['allowed'] == expected, f"unexpected CPU mask on TID {tid}")
    require({pid, *tids} <= starts.keys(), 'missing main or worker thread')
    if first is not None:
        initial = {t['tid']:t['start'] for t in first['threads']}
        require(all(initial[t] == starts[t] for t in [pid, *tids]), 'Linux TID reused')
        require(sample['at_ns'] > previous['at_ns'], 'unordered affinity samples')
    return tids


def validate(record, cpus, masks):
    """Recheck the complete capture offline without changing any CPU masks."""
    pair, targets = _layout(cpus, masks)
    pid, snapshots = record['pid'], record['snapshots']
    require(record['requested'] == targets and record['cpus'] == pair, 'incorrect pinning request')
    require(len(snapshots) >= 5 and [s['phase'] for s in snapshots] ==
            ['initial', 'prepared', 'ready'] + ['during'] * (len(snapshots) - 4) + ['end'],
            'missing or out-of-order affinity checks')
    prior = None
    for snap in snapshots:
        tids = _snapshot(snap, pid, pair, targets, snapshots[0] if prior else None, prior)
        require(record['tids'] == tids, 'recorded worker order changed')
        prior = snap
    require(snapshots[-2]['identity']['seq'] > snapshots[2]['identity']['seq'],
            'no fresh Tokio identity during measurement')
    final = record['final']
    _identity(final, pid, pair, len(targets), prior['identity'])
    require(final['seq'] > prior['identity']['seq'] and record['exit_code'] == 0,
            'missing graceful shutdown')
    require(len(final['started']) - len(final['stopped']) ==
            len(targets) + final['num_blocking_threads'], 'blocking count mismatch')


class Controller:
    """Use after startup checks and before launching the load generator."""

    def __init__(self, proc, path, binary, cpus, masks):
        self.proc = proc
        self.path = Path(path).resolve(strict=True)
        self.binary = Path(binary).resolve(strict=True)
        self.pair, self.targets = _layout(cpus, masks)
        require(set(self.pair) <= os.sched_getaffinity(0), 'CPU outside controller mask')
        self.root = PROC / str(proc.pid)
        self.scope = _scope(proc.pid)
        self.start = int(_stat(self.root)[19])
        self.snapshots = []
        self.record = dict(pid=proc.pid, start=self.start, scope=str(self.scope),
                           cpus=self.pair, requested=self.targets, snapshots=self.snapshots)

    def _guard(self):
        p = self.proc
        require(p.poll() is None and self.root.stat().st_uid == os.getuid() and
                int(_stat(self.root)[1]) == os.getpid() and
                (self.root/'exe').resolve(strict=True) == self.binary and
                (self.root/'cwd').resolve(strict=True) == self.path and
                _scope(p.pid) == self.scope and _members(self.scope) == {p.pid:self.start},
                'not our isolated child')

    def _capture(self, phase):
        self._guard()
        identity = json.loads((self.path/'identity.json').read_text())
        threads = []
        for task in (self.root/'task').iterdir():
            tid = int(task.name)
            threads.append(dict(tid=tid, start=int(_stat(task)[19]),
                                allowed=sorted(os.sched_getaffinity(tid))))
        snap = dict(phase=phase, at_ns=time.monotonic_ns(), identity=identity, threads=threads)
        samples = self.snapshots
        tids = _snapshot(snap, self.proc.pid, self.pair, self.targets,
                         samples[0] if samples else None, samples[-1] if samples else None)
        samples.append(snap)
        return tids

    def prepare(self):
        require(not self.snapshots, 'worker assignment attempted twice')
        tids = self.record['tids'] = self._capture('initial')
        starts = {t['tid']:t['start'] for t in self.snapshots[0]['threads']}
        for tid, mask in zip(tids, self.targets, strict=True):
            self._guard()
            task = self.root/'task'/str(tid)
            require(task.stat().st_uid == os.getuid() and int(_stat(task)[19]) == starts[tid],
                    'worker no longer belongs to child')
            os.sched_setaffinity(tid, mask)
        self._capture('prepared')

    def check(self, phase):
        require(phase in ('ready', 'during', 'end') and len(self.snapshots) >= 2,
                'invalid affinity check')
        self._capture(phase)

    def finish(self):
        require(self.proc.poll() == 0, 'child failed to exit normally')
        self.record['exit_code'] = self.proc.returncode
        self.record['final'] = json.loads((self.path/'identity-final.json').read_text())
        validate(self.record, self.pair, self.targets)
        return self.record
