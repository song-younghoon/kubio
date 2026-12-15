"""Offline tests of the drain ledger. No connections are started here."""
import unittest

from m17_drain import DATA, IDLE, ROUNDS, WAIT_MS, WIDTH, config, plan, summary, validate


def record():
    # Synthetic monotonically growing memory makes the sign of every
    # reported change independently checkable.
    def point(i, active, idle, tick):
        count = i*WIDTH
        reused = max(0, i-1)*IDLE
        completed = count-active
        state = dict(active_requests=active, connections=active, requests_total=count,
                     bytes_total=completed*len(DATA), rejected_total=0, aborted=0)
        state['2xx'] = completed
        return dict(status=state, origin_active=active, origin_idle=idle,
                    inbound_permits=active, upstream_permits=None, buffer_capacity_bytes=None,
                    calls=count, accepts=count-reused, reused=reused, fds=12+2*active+idle,
                    kib=dict(Pss=1024+tick, Pss_Anon=512, Pss_File=512+tick, Private_Dirty=100),
                    t_s=tick*.01)

    def row(i):
        return dict(full=point(i, WIDTH, 0, 2*i-1), idle=point(i, 0, IDLE, 2*i), verified=WIDTH)

    data = dict(plan=plan(__file__, __file__), elapsed_s=3)
    for pid, arm in enumerate('AB', 100):
        burst = 1+ROUNDS
        data[arm] = dict(port=2000, origin_port=3000, config=config(2000, 3000), pid=pid,
                         sha256=data['plan']['binaries'][arm], exit_code=0, control_removed=True,
                         errors=[], start=point(0, 0, 0, 0), warmup=row(1),
                         rounds=[row(i) for i in range(2, burst+1)],
                         quiescent=point(burst, 0, IDLE, 80), end=point(burst, 0, 0, 110))
    return data


class Drain(unittest.TestCase):
    def test_warmup_excluded(self):
        a = summary(record())['A']
        self.assertEqual(a['samples']['warmup']['calls'], WIDTH)
        self.assertEqual(a['samples']['6']['calls'], 7*WIDTH)
        self.assertEqual(a['samples']['24']['reused'], 24*IDLE)
        self.assertEqual(a['changes_kib']['Pss']['after_24_minus_12'], 24)
        self.assertEqual(a['changes_kib']['Pss']['released_on_close'], -30)

    def test_incomplete_or_wrong_window(self):
        for defect in ('missing', 'mismatch', 'idle', 'short', 'reused', 'incomplete'):
            data = record()
            b = data['B']
            if defect == 'missing':
                b['rounds'].pop()
            elif defect == 'mismatch':
                b['sha256'] = '0'*64
            elif defect == 'idle':
                b['quiescent']['origin_idle'] -= 1
            elif defect == 'short':
                b['end']['t_s'] = b['quiescent']['t_s'] + (WAIT_MS-10)/1000
            elif defect == 'reused':
                b['rounds'][0]['full']['reused'] -= 1
            else:
                b['rounds'][-1]['verified'] -= 1
            with self.subTest(defect=defect), self.assertRaises(ValueError):
                validate(data)

    def test_residual_resources(self):
        for field in ('fds', 'inbound_permits', 'origin_active', 'origin_idle'):
            data = record()
            data['A']['end'][field] += 2
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate(data)


if __name__ == '__main__':
    unittest.main()
