"""Offline checks for M16 paired origin and downstream captures."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from m16_equivalence import AUTH, CASES, canonical, validate


class Equivalent(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pair = json.loads((Path(__file__).parent/'results/m16/smoke.json').read_text())['equivalence']

    def test_actual_pair(self):
        validate(self.pair)

    def test_different_nonduplicate_name_order_preserves_http_equivalence(self):
        d = deepcopy(self.pair)
        for endpoint in ('client','origin'):
            h = d['B'][endpoint][0]['headers']
            # Move an unambiguous single-valued field, retaining duplicate order.
            key = 'x-request-id' if endpoint=='client' else 'host'
            i = next(i for i,(k,_) in enumerate(h) if k.lower()==key)
            name,val = h.pop(i)
            h.insert(0,[name.upper(),val])
        validate(d)

    def test_only_generated_date_is_ignored(self):
        for code in (200,308,400,404):
            d = deepcopy(self.pair)
            i = next(i for i,c in enumerate(CASES) if c.code==code)
            date, = [h for h in d['B']['client'][i]['headers'] if h[0].lower()=='date']
            date[1] = 'Thu, 01 Jan 1970 00:00:00 GMT'
            if code==200:
                with self.assertRaises(ValueError):
                    validate(d)
            else:
                validate(d)
        with self.assertRaises(ValueError):
            canonical({'headers':[['date','invalid date']]},local=True)

    def test_mutated_duplicate_order(self):
        for endpoint,key in (('origin','cookie'),('origin','x-trace'),('client','set-cookie')):
            d = deepcopy(self.pair)
            for arm in 'AB':
                h = d[arm][endpoint][0]['headers']
                i,j = [i for i,(k,_) in enumerate(h) if k.lower()==key]
                h[i],h[j] = h[j],h[i]
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate(d)

    def test_auth_rewrite_or_spoof_leak_on_both_arms(self):
        for key in ('x-forwarded-uri','x-forwarded-for','x-real-ip','x-trace'):
            d = deepcopy(self.pair)
            for arm in 'AB':
                auth = next(r for r in d[arm]['origin'] if r['target']==AUTH)
                auth['headers'].append([key,'spoof'])
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate(d)

    def test_denied_reaches_origin_or_lost_keep_alive(self):
        denied = next(i for i,c in enumerate(CASES) if c.code==403)
        for key in ('origin_counts','peer_ports'):
            d = deepcopy(self.pair)
            for arm in 'AB':
                d[arm][key][denied] += 1
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate(d)

    def test_body_or_streaming_change(self):
        for endpoint,key in (('origin','prefix_hex'),('client','body_hex'),('client','prefix_hex')):
            d = deepcopy(self.pair)
            for arm in 'AB':
                next(item for item in d[arm][endpoint] if item['prefix_hex'])[key] = ''
            with self.subTest(endpoint=endpoint,key=key), self.assertRaises(ValueError):
                validate(d)
        for code in (204,308):
            d = deepcopy(self.pair)
            for arm in 'AB':
                next(item for item in d[arm]['client'] if item['status']==code)['body_hex'] = '00'
            with self.subTest(code=code), self.assertRaises(ValueError):
                validate(d)

    def test_unexpected_field_change_on_one_side(self):
        for endpoint in ('client','origin'):
            d = deepcopy(self.pair)
            d['B'][endpoint][0]['headers'].append(['x-extra','not-in-A'])
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                validate(d)


if __name__=='__main__':
    unittest.main()
