"""Use prior raw h1 data to exercise the M13 checker before any new traffic."""
import json
from pathlib import Path
import unittest

from m13 import config
from m13_audit import audit, client, identity


class Evidence(unittest.TestCase):
    def setUp(self):
        data = json.loads((Path(__file__).parent/'results/m12/smoke.json').read_text())
        self.row = data['rows'][0]
        self.meta = data['meta']
        self.m = self.row['metrics']
        for part in [self.m,*self.m['lanes']]:
            part['started'] = part['ok']+part['errors']
        for peer in self.m['sockets']:
            peer['dials'] = 1

    def test_pooled_quantile(self):
        targets = self.row['targets']
        client(self.m,'closed',1,targets)
        self.m['p99_ms'] *= 2
        with self.assertRaises(ValueError):
            client(self.m,'closed',1,targets)

    def test_pooled_buckets(self):
        lane = self.m['lanes'][0]
        hist = lane['histogram']
        hist['1'] = hist.pop(min(hist,key=int))
        with self.assertRaises(ValueError):
            client(self.m,'closed',1,self.row['targets'])

    def test_redial(self):
        self.m['sockets'][0]['dials'] = 2
        with self.assertRaises(ValueError):
            client(self.m,'closed',1,self.row['targets'])

    def test_listener(self):
        p = self.row['processes'][0]
        self.meta['euid'] = p['euid'] = 1000
        self.row['start_ns'] = p['prepared_ns'] = self.row['window_ns']['sent']-1
        self.row['listening'] = []
        for i,proto in enumerate(('http','https')):
            for key in ('identity','final'):
                item = p[key]
                item['euid'] = 1000
                s = item['sets'][0]
                s[proto+'_socket'] = dict(inode=500+i,fd=60+i,reuseport=False)
            self.row['listening'].append(dict(inode=500+i,fd=60+i,euid=1000,pid=p['pid'],
                ip='127.0.0.1',port=int(s[proto].split(':')[1]),state='0A'))
        identity(self.row,self.meta)
        self.row['listening'][0]['inode'] = 501
        with self.assertRaises(ValueError):
            identity(self.row,self.meta)

    def test_pending_and_budget(self):
        for phase,branch in [('smoke',None),('primary',None),('follow','R1'),('follow','C1'),
                             ('follow','distribution')]:
            cfg = config(phase,branch)
            self.assertLessEqual(cfg['estimate_s'],cfg['budget_s'])
            with self.assertRaises(ValueError):
                audit(dict(cfg=cfg,rows=[],complete=False,schema='m13',pending={}))
        with self.assertRaises(ValueError):
            config('follow')
