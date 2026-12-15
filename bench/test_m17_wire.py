"""Offline checks for the M17 lifetime and streaming evidence."""
import asyncio
import unittest

from m17_wire import CASES, DATE, HOST, IP, PREFIX, config, data, receive, signature, validate


def trace():
    result = dict(origin_port=4444)
    for key, port in zip('AB', (8001, 8002), strict=True):
        row = result[key] = dict(sha256='a'*64, port=port, config=config(port, 4444),
                                 errors=[], exit_code=0, control_removed=True,
                                 final=dict(requests_total=len(CASES), rejected_total=0,
                                            active_requests=0, connections=0),
                                 closed=['idle', 'close', 'cut', 'cancel'], client=[], origin=[])
        inbound, outbound = port+100, port+200
        for c in CASES:
            req = {'x-case':c.label, 'host':f'{IP}:4444', 'x-forwarded-for':IP,
                   'x-forwarded-host':HOST, 'x-forwarded-proto':'http'}
            res = {'x-reply':c.label, 'content-type':'application/octet-stream', 'date':DATE}
            chunked = c.label == 'trailers'
            if chunked:
                for fields in (req, res):
                    fields.update({'transfer-encoding':'chunked', 'trailer':'X-End'})
                req['te'] = 'trailers'
            else:
                req['content-length'] = str(c.upload)
                res['content-length'] = str(c.download)
            full = c.label not in ('cut', 'cancel')
            payload = data(c, False)
            row['origin'].append(dict(port=outbound, line=c.request_line(), headers=req,
                                      body=signature(data(c, True)),
                                      trailers={'x-end':'uploaded'} if chunked else {}))
            row['client'].append(dict(port=inbound, line='HTTP/1.1 200 OK', headers=res,
                                      body=signature(payload if full else payload[:PREFIX]),
                                      trailers={'x-end':'downloaded'} if chunked else {},
                                      complete=full))
            inbound += int(not full)*10
            outbound += int(not full or c.label in ('idle','close'))*10
    return result


class Wire(unittest.TestCase):
    def test_reference(self):
        self.assertTrue(validate(trace()))

    def test_wrong_bytes_or_origin_reuse_on_both(self):
        for fault in ('upload','tail','invalid-reuse','dial','duplicate','trailer','incomplete'):
            result = trace()
            for key in 'AB':
                rx, tx = result[key]['origin'], result[key]['client']
                if fault == 'upload':
                    rx[3]['body']['size'] -= 1
                elif fault == 'tail':
                    tx[4]['body'] = tx[1]['body']
                elif fault == 'invalid-reuse':
                    rx[-1]['port'] = rx[-2]['port']
                elif fault == 'dial':
                    rx[1]['port'] += 10
                elif fault == 'duplicate':
                    rx.insert(4, rx[3])
                elif fault == 'trailer':
                    tx[5]['trailers'].clear()
                else:
                    tx[-2]['complete'] = True
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                validate(result)

    def test_different_metadata(self):
        result = trace()
        result['B']['origin'][1]['headers']['x-extra'] = 'different'
        with self.assertRaises(ValueError):
            validate(result)


class Framing(unittest.IsolatedAsyncioTestCase):
    async def test_chunked(self):
        reader = asyncio.StreamReader()
        reader.feed_data(b'1\r\na\r\n2\r\nbc\r\n0\r\nX-End: ok\r\n\r\n')
        reader.feed_eof()
        received = await receive(reader, {'transfer-encoding':'chunked'}, 3)
        self.assertEqual(received, dict(body=signature(b'abc'), trailers={'x-end':'ok'}))

    async def test_truncated(self):
        reader = asyncio.StreamReader()
        reader.feed_data(b'3\r\nab')
        reader.feed_eof()
        with self.assertRaises(asyncio.IncompleteReadError):
            await receive(reader, {'transfer-encoding':'chunked'}, 3)


if __name__ == '__main__':
    unittest.main()
