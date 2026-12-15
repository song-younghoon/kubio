"""Offline tests for controlled admission. No sockets or load."""
import asyncio
from copy import deepcopy
import unittest

from m14_gate import REASONS, Request, UNAVAILABLE, _check, placement


class PermitSnapshot(unittest.TestCase):
    def setUp(self):
        self.counts = dict.fromkeys(REASONS, 0)
        self.counts['local_full'] = 1
        self.point = dict(held=[64, 63], peak=127, waiters=0, acquired=127, released=0,
                          by_owner=[64, 63], returns=[0, 0], reasons=self.counts.copy(),
                          attempts=[65, 63], admission_503=[1, 0], binding=dict(unique_free=1))

    def verify(self, state):
        _check(state, [64, 63], 127, self.counts, 127)

    def test_slot_and_owner_balance(self):
        self.verify(self.point)
        for key, bad in [('binding', dict(unique_free=0)), ('by_owner', [63, 64]),
                         ('held', [65, 63]), ('returns', [0, 1]), ('peak', 129),
                         ('attempts', [66, 63]), ('admission_503', [0, 0]), ('waiters', 1)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.verify(dict(self.point, **{key: bad}))

    def test_missing_or_wrong_attribution(self):
        state = deepcopy(self.point)
        del state['reasons']['header_timeout']
        with self.assertRaises(KeyError):
            self.verify(state)
        self.point['reasons'].update(local_full=0, origin_503=1)
        with self.assertRaises(ValueError):
            self.verify(self.point)

    def test_directions(self):
        self.assertEqual(placement('A', 0, 65, 63), [128, 0])
        self.assertEqual(placement('L', 1, 64, 63), [63, 64])
        self.assertEqual(placement('G', 1, 65, 63), [63, 65])


class Reply(unittest.IsolatedAsyncioTestCase):
    async def test_rejection_body(self):
        class Writer:
            def close(self):
                pass

        for valid in (True, False):
            reader = asyncio.StreamReader()
            body = UNAVAILABLE if valid else b'!'*len(UNAVAILABLE)
            reader.feed_data(f'HTTP/1.1 503 Service Unavailable\r\nContent-Length: '
                             f'{len(body)}\r\n\r\n'.encode() + body)
            response = Request(reader, Writer(), None)
            if valid:
                self.assertEqual(await response.read(503, UNAVAILABLE), 503)
            else:
                with self.assertRaises(ValueError):
                    await response.read(503, UNAVAILABLE)
