"""Synthetic M11 identity and CPU-mask checks. No process affinity is changed."""
from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

from m11_affinity import Controller, _layout, validate


PAIR = [4, 7]
PIN = [[7], [4]]


def capture(masks):
    # Startup order differs from worker order. The blocking thread starts first.
    tids = [73, 59][:len(masks)]
    events = [dict(tid=t, rust_id=f'ThreadId({i})', allowed='4,7')
              for i, t in enumerate([58, *reversed(tids)], 2)]
    workers = [dict(index=i, tid=t, rust_id=events[-1-i]['rust_id'])
               for i, t in enumerate(tids)]
    identity = dict(pid=51, num_workers=len(tids), num_blocking_threads=1,
                    started=events, stopped=[], workers=workers)
    snapshots = []
    for i, phase in enumerate(['initial', 'prepared', 'ready', 'during', 'end']):
        ids = dict(deepcopy(identity), seq=i+1)
        assigned = dict(zip(tids, masks)) if i else {}
        threads = [dict(tid=t, start=t+3, allowed=assigned.get(t, PAIR))
                   for t in [51, 58, *tids]]
        snapshots.append(dict(phase=phase, at_ns=10+i, identity=ids, threads=threads))
    return dict(pid=51, cpus=PAIR, requested=masks, tids=tids, snapshots=snapshots,
                exit_code=0, final=dict(identity, seq=6))


class Placement(unittest.TestCase):
    def test_all_layouts_including_swapped_targets(self):
        for masks in ([PAIR, PAIR], PIN, [PAIR], [[4]], [[7]]):
            validate(capture(masks), PAIR, masks)

    def test_invalid_cpu_selection(self):
        for cpus, targets in (([4, 4], [[4]]), ([-1, 1], [[1]]),
                              (PAIR, [[4], [4]]), (PAIR, [[7], PAIR]),
                              (PAIR, [[5]]), (PAIR, []), (PAIR, [[], [7]])):
            with self.subTest(cpus=cpus, targets=targets), self.assertRaises(ValueError):
                _layout(cpus, targets)

    def test_refuse_ambiguous_identity(self):
        for key in ('duplicate', 'blocking', 'stopped', 'replacement', 'tid_reused', 'missing'):
            r = capture(PIN)
            mid = r['snapshots'][3]
            raw = mid['identity']
            if key == 'duplicate':
                raw['workers'][0] = dict(raw['workers'][1], index=0)
            if key == 'blocking':
                raw['workers'][0]['tid'] = 58
            if key == 'stopped':
                raw['stopped'].append(raw['workers'][0]['rust_id'])
            if key == 'replacement':
                r['final']['workers'].reverse()
            if key == 'tid_reused':
                mid['threads'][-1]['start'] += 1
            if key == 'missing':
                raw['started'].pop()
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate(r, PAIR, PIN)

    def test_every_thread_at_every_stage(self):
        for i in range(5):
            for j in range(4):
                r = capture(PIN)
                thread = r['snapshots'][i]['threads'][j]
                thread['allowed'] = PAIR if len(thread['allowed']) == 1 else [4]
                with self.subTest(stage=i, thread=j), self.assertRaisesRegex(ValueError, 'CPU mask'):
                    validate(r, PAIR, PIN)

    def test_transient_blocking_thread_inheritance(self):
        r = capture(PIN)
        # Starts and stops between two Linux snapshots. Tokio hooks still see it.
        event = dict(tid=81, rust_id='ThreadId(6)', allowed='7')
        r['final']['started'].append(event)
        r['final']['stopped'].append(event['rust_id'])
        with self.assertRaisesRegex(ValueError, 'inherited'):
            validate(r, PAIR, PIN)
        event['allowed'] = '4,7'
        validate(r, PAIR, PIN)

    def test_missing_or_stale_observation_and_unclean_exit(self):
        r = capture(PIN)
        r['snapshots'].pop(3)
        with self.assertRaisesRegex(ValueError, 'missing'):
            validate(r, PAIR, PIN)
        r = capture(PIN)
        r['snapshots'][3]['identity']['seq'] = r['snapshots'][2]['identity']['seq']
        with self.assertRaisesRegex(ValueError, 'no fresh'):
            validate(r, PAIR, PIN)
        r = capture(PIN)
        r['exit_code'] = -9
        with self.assertRaisesRegex(ValueError, 'shutdown'):
            validate(r, PAIR, PIN)

    def test_never_pin_unverified_child(self):
        ctl = Controller.__new__(Controller)
        ctl.snapshots = []
        ctl.proc = Mock()
        ctl.proc.poll.return_value = 1
        with patch('m11_affinity.os.sched_setaffinity') as pin, self.assertRaises(ValueError):
            ctl.prepare()
        pin.assert_not_called()
