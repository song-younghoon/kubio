"""L1 paired wire traces. Alternate sites on a single client connection per arm."""
from contextlib import closing
from email.utils import format_datetime, parsedate_to_datetime
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
import re
import threading
import time
from typing import NamedTuple

from experiment import digest
from m8 import PROXY
from m8_report import require
from m8_server import IP, ports, process
from m12 import status
from m15_equivalence import DATE, Origin as Echo, config as base_config, exchange, payload, values

RULES = {
    'date': 'Validate and mask Hyper Date on local replies only. The origin sends a fixed Date.',
    'headers': 'Keep raw fields. Compare names case-insensitively, preserving all values in '
               'wire order per name. Same-name duplicates, including cookies, stay separate.',
    'request_id': 'Fresh processes, one connection, exact sequential IDs starting at 1.',
}
KB = bytes(range(256))*4
AUTH = '/auth?mode=check'


class Case(NamedTuple):
    host: str
    method: str
    target: str
    upstream: str | None
    edit: str | None = None
    code: int = 200
    body: bytes = b''


CASES = (
    Case('localhost', 'GET', '/api', '/', 'strip'),
    Case('api.localhost', 'GET', '/api', '/api'),
    Case('LOCALHOST:8001', 'GET', '/fixed?x=%2F&x=2', '/changed?x=%2F&x=2', 'rewrite'),
    Case('api.localhost', 'GET', '/private?x=%2F', None, code=403),
    Case('localhost', 'POST', '/%61pi/a%20b?z=+&z=%20', '/a%20b?z=+&z=%20', 'strip', 200, b'\xff\0hello'),
    Case('API.localhost:8100', 'POST', '/private?x=one&x=two', '/secret?x=one&x=two',
         'verified', 200, b'auth-body'),
    Case('localhost', 'HEAD', '/plain/item', '/plain/item'),
    Case('api.localhost', 'GET', '/old', None, code=308),
    Case('localhost', 'POST', '/api?empty=', '/?empty=', 'strip'),
    Case('api.localhost', 'GET', '/kb', '/kb'),
    Case('localhost', 'PUT', '/fixed?y=%23', '/changed?y=%23', 'rewrite', 201, KB),
    Case('api.localhost', 'GET', '/empty', '/empty', code=204),
    Case('localhost', 'GET', '/plain/no-edits', '/plain/no-edits'),
    Case('api.localhost', 'GET', '/filter?mode=a+b&mode=no&k=%2B', '/match?mode=a+b&mode=no&k=%2B', 'matched'),
    Case('api.localhost', 'GET', '/filter?mode=no&k=%2B', '/filter?mode=no&k=%2B'),
    Case('localhost', 'GET', '/api/conflict', None, code=400),
    Case('unknown.localhost', 'GET', '/api', None, code=404),
    Case('localhost.:8002', 'GET', '/api/next?x=3', '/next?x=3', 'strip'),
)


def config(port, origin):
    return base_config(port, origin) + f'''
[[site]]
host = "api.localhost"
tls = "off"
[[site.route]]
path = "/old"
redirect = "/new"
[[site.route]]
path = "/private"
forward_auth = "http://{IP}:{origin}{AUTH}"
rewrite = "/secret"
request_headers = {{ x-route = "verified" }}
response_headers = {{ x-result = "verified" }}
upstream = "shared"
[[site.route]]
path = "/filter"
query = {{ mode = "a b", k = "+" }}
headers = {{ x-match = "ok" }}
rewrite = "/match"
remove_request_headers = ["x-private"]
request_headers = {{ x-route = "matched" }}
response_headers = {{ x-result = "matched" }}
upstream = "shared"
[[site.route]]
upstream = "shared"
'''


def requests():
    for n, c in enumerate(CASES, 1):
        h = [['Host', c.host]]
        if c.target != '/plain/no-edits':
            h.extend([['X-Trace', f'first-{n}'], ['X-Trace', f'second-{n}'],
                      ['X-Route', f'input-{n}'], ['Cookie', f'id={n}'],
                      ['Cookie', 'grant=yes' if c.edit=='verified' else 'grant=no'],
                      ['X-Forwarded-For','forged'], ['X-Forwarded-For','second'],
                      ['X-Forwarded-Host','untrusted'], ['X-Forwarded-Proto','https'],
                      ['X-Forwarded-Uri','/untrusted'], ['X-Forwarded-Method','DELETE'],
                      ['Forwarded','for=untrusted'], ['X-Real-IP','untrusted'],
                      ['CF-Connecting-IP','untrusted'], ['True-Client-IP','untrusted']])
            if n%2:
                h.extend([['Connection','X-Drop'], ['Connection','keep-alive, X-Other'],
                          ['X-Drop','one'], ['X-Other','two'], ['Proxy-Authorization','fixture']])
            if c.target.startswith('/private?'):
                h.append(['Authorization','Fixture local'])
            if c.target.startswith('/filter?'):
                h.extend([['X-Match','wrong'], ['X-Match','ok'], ['X-Private','remove-me']])
            if c.code==400:
                h.append(['Connection','x-RoUtE'])
        if c.method in ('POST','PUT'):
            h.append(['Content-Length',str(len(c.body))])
        yield dict(method=c.method,target=c.target,headers=h,body_hex=c.body.hex())


class Origin(Echo):
    """Use M15's streaming echo for ordinary paths, plus an auth and body fixture."""
    def do_GET(self):
        if self.path not in (AUTH,'/kb','/empty'):
            return super().do_GET()
        self.server.received.append(dict(method=self.command,target=self.path,
            version=self.request_version,headers=[list(kv) for kv in self.headers.raw_items()],
            body_hex=self.rfile.read(int(self.headers.get('Content-Length',0))).hex(),prefix_hex=''))
        if self.path==AUTH and 'grant=yes' not in self.headers.get_all('Cookie',[]):
            code, data = 403,b'denied'
        elif self.path=='/kb':
            code, data = 200,KB
        else:
            code, data = 204,b''
        self.send_response_only(code)
        self.send_header('Date',DATE)
        if code!=204:
            self.send_header('Content-Length',str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def run(folder,binary,port,origin,inputs):
    folder.mkdir()
    cfg = folder/'kubio.toml'
    cfg.write_text(config(port,origin.server_port))
    control = folder/'.kubio/kubio.toml.sock'
    origin.received,origin.upload,origin.download = [],threading.Event(),threading.Event()
    clients,peers,counts = [],[],[]
    with process([binary.resolve(),'run','-c',cfg.resolve()],folder,PROXY,False) as proc:
        until = time.monotonic()+.7
        while not control.is_socket():
            require(proc.poll() is None and time.monotonic()<until,'startup')
            time.sleep(.003)
        initial = status(folder)
        with closing(HTTPConnection(IP,port,timeout=.8)) as conn:
            conn.connect()
            first = conn.sock
            for request in inputs:
                before = len(origin.received)
                clients.append(exchange(conn,request,origin))
                counts.append(len(origin.received)-before)
                require(conn.sock is first,'connection replaced')
                peers.append(first.getsockname()[1])
            final = status(folder)
        proc.terminate()
        code = proc.wait(timeout=.6)
    return dict(sha256=digest(binary), port=port,config=cfg.read_text(),peer_ports=peers,
                initial=initial,final=final,exit_code=code,control_removed=not control.exists(),
                client=clients,origin=origin.received,origin_counts=counts)


def check(root: Path, a: Path, b: Path) -> dict:
    with ThreadingHTTPServer((IP,0),Origin) as server:
        thread = threading.Thread(target=server.serve_forever,args=(.01,),daemon=True)
        thread.start()
        try:
            result = dict(origin_port=server.server_port,inputs=list(requests()),rules=RULES)
            for arm,binary,port in zip('AB',(a,b),ports(2),strict=True):
                result[arm] = run(root/('equivalence-'+arm),binary,port,server,result['inputs'])
            return result
        finally:
            server.shutdown()
            thread.join()


def canonical(record,local=False):
    headers = {}
    for name,value in record['headers']:
        headers.setdefault(name.lower(),[]).append(value)
    if local:
        dates = headers.get('date',[])
        require(len(dates)==1,'local date count')
        require(format_datetime(parsedate_to_datetime(dates[0]),usegmt=True)==dates[0],'invalid Date')
        headers['date'] = ['<generated>']
    return dict(record,headers=headers)


def expect_headers(record,expected):
    for key,vals in expected.items():
        require(values(record,key)==vals,f'unexpected {key} on {record.get("target","response")}')


def validate_origin(seen,req,c,port,auth):
    stream = c.method=='PUT' and not auth
    require(seen['version']=='HTTP/1.1' and seen['method']==('GET' if auth else c.method)
            and seen['target']==(AUTH if auth else c.upstream)
            and seen['body_hex']==('' if auth else c.body.hex())
            and seen['prefix_hex']==(c.body[:8].hex() if stream else ''),'origin request')
    expect_headers(seen,{
        'host':[f'{IP}:{port}'], 'x-forwarded-for':[IP], 'x-forwarded-host':[c.host],
        'x-forwarded-proto':['http'], 'x-forwarded-uri':[c.target] if auth else [],
        'x-forwarded-method':[c.method] if auth else [], 'forwarded':[], 'x-real-ip':[],
        'cf-connecting-ip':[], 'true-client-ip':[], 'connection':[], 'x-drop':[], 'x-other':[],
        'proxy-authorization':[], 'cookie':values(req,'cookie'), 'authorization':values(req,'authorization'),
        'x-route':[] if auth else [c.edit] if c.edit else values(req,'x-route'),
        'x-trace':[] if auth else values(req,'x-trace'),
        'x-private':[] if auth or c.edit=='matched' else values(req,'x-private'),
    })


def validate(result):
    require(result['inputs']==list(requests()) and result['rules']==RULES,'different inputs or rules')
    a,b = result['A'],result['B']
    counts = [int(c.target.startswith('/private?'))+int(c.upstream is not None) for c in CASES]
    for arm in (a,b):
        require(re.fullmatch('[a-f0-9]{64}',arm['sha256']) is not None,'executable digest')
        require(arm['config']==config(arm['port'],result['origin_port']),'configuration')
        require(arm['exit_code']==0 and arm['control_removed'],'shutdown')
        require(len(arm['peer_ports'])==len(CASES) and len(set(arm['peer_ports']))==1,'connection reuse')
        require(arm['origin_counts']==counts and len(arm['origin'])==sum(counts),'unexpected forwarding')
        end = arm['final']
        require(arm['initial']['requests_total']==0 and end['requests_total']==len(CASES)
                and end['connections']==1 and end['active_requests']==end['rejected_total']==0,
                'request accounting')
    require(list(map(canonical,a['origin']))==list(map(canonical,b['origin'])),'different origin calls')
    seen = iter(a['origin'])
    responses = zip(CASES,result['inputs'],a['client'],b['client'],strict=True)
    for i,(c,req,r,s) in enumerate(responses,1):
        if c.target.startswith('/private?'):
            validate_origin(next(seen),req,c,result['origin_port'],True)
        if c.upstream is not None:
            validate_origin(next(seen),req,c,result['origin_port'],False)
        local = c.upstream is None and c.code!=403
        require(canonical(r,local)==canonical(s,local),f'different client response {i}')
        if local or c.code==204:
            data = b''
        elif c.code==403:
            data = b'denied'
        elif c.target=='/kb':
            data = KB
        else:
            data = payload(c.upstream,c.body)
        require(r['version']==11 and r['status']==c.code
                and r['body_hex']==('' if c.method=='HEAD' else data.hex())
                and r['prefix_hex']==(data[:8].hex() if c.method=='PUT' else ''),f'client response {i}')
        echo = c.upstream is not None and c.target not in ('/kb','/empty')
        expect_headers(r,{'x-request-id':[str(i)], 'x-hop':[], 'connection':[],
                          'location':['/new'] if c.code==308 else [],
                          'set-cookie':['a=1','b=2'] if echo else [],
                          'x-result':[c.edit or 'origin'] if echo else []})
        if not local:
            expect_headers(r,{'date':[DATE],'content-length':[] if c.code==204 else [str(len(data))]})
