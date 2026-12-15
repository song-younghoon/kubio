"""Reject misleading multiplexing results without opening any sockets."""
import copy
import unittest

from m18_mux import CASES, HOST, IDS, PREFIX, RESET, content, signature, validate_stream


def sample(proto):
    first, second, third = IDS[proto]
    head = {'x-forwarded-host': HOST, 'x-forwarded-proto': 'https'}
    calls = [dict(label=c, headers=head, body=dict(body=signature(b''), trailers={}),
                  peer=4000+i) for i, c in enumerate(CASES)]
    responses = [dict(stream=i, status='200', label=c, complete=i != first,
                      body=signature(content(c)[:PREFIX] if i == first else content(c)))
                 for i, c in zip(IDS[proto], CASES)]

    def state(active):
        return dict(active_requests=active, connections=int(active > 0), rejected_total=0)

    return dict(alpn=proto, calls=calls, errors=[], responses=responses,
                overlap=state(2), after_cancel=state(1), final=state(0),
                completion=[third, second], origin_disconnected=True, cancel_code=RESET[proto],
                prefix=[signature(content(c)[:PREFIX]) for c in CASES[:2]])


class Multiplexing(unittest.TestCase):
    def test_integrity(self):
        for proto in IDS:
            valid = sample(proto)
            validate_stream(valid, proto)
            for path, value in [
                    (['origin_disconnected'], False), (['alpn'], 'http/1.1'),
                    (['cancel_code'], 0), (['calls', 1, 'label'], 'cancel'),
                    (['calls', 0, 'headers', 'x-forwarded-proto'], 'http'),
                    (['responses', 1, 'complete'], False),
                    (['responses', 2, 'body'], signature(b'bad')),
                    (['responses', 0, 'complete'], True), (['prefix'], []),
                    (['completion'], valid['completion'][::-1]),
                    (['overlap', 'connections'], 2), (['after_cancel', 'active_requests'], 2),
                    (['final', 'active_requests'], 1)]:
                with self.subTest(proto=proto, path=path), self.assertRaises(ValueError):
                    rec = copy.deepcopy(valid)
                    field = rec
                    for key in path[:-1]:
                        field = field[key]
                    field[path[-1]] = value
                    validate_stream(rec, proto)


if __name__ == '__main__':
    unittest.main()
