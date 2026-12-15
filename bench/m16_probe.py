"""Build an isolated, non-scored source probe with the exact locked Hyper version."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

from experiment import digest
from m8 import HERE, work

FIELDS = ['receive','origin','unknown','receive_8k','origin_8k','unknown_8k',
          'receive_reclaimed','origin_reclaimed','unknown_reclaimed',
          'host_parse','route_parts','forward','fixed_hop_removals','path_clone',
          'retry_deadline','response_placeholder','boxed_server_timer','access_clone']


def edit(path, old, new):
    s = path.read_text()
    if s.count(old)!=1:
        raise ValueError(old)
    path.write_text(s.replace(old,new))


def hyper_copy():
    root = work()
    dst = root/'hyper16'
    if dst.exists():
        return dst
    original, = (Path(os.environ['CARGO_HOME'])/'registry/src').glob('*/hyper-1.13.1')
    shutil.copytree(original,dst)
    shutil.copyfile(HERE/'m16_probe.rs',dst/'src/m16.rs')
    with (dst/'src/lib.rs').open('a') as f:
        print('\n#[doc(hidden)]\npub mod m16;',file=f)
    edit(dst/'src/proto/h1/io.rs','self.read_buf.reserve(next);','''let kind = crate::m16::role::<T>();
            crate::m16::hit(kind, 1);
            let initial = next == 8192 && self.read_buf.is_empty();
            if self.read_buf.try_reclaim(next) {
                crate::m16::hit(6 + kind, 1);
            } else {
                self.read_buf.reserve(next);
                if initial && self.read_buf.capacity() == 8192 {
                    crate::m16::hit(3 + kind, 1);
                }
            }''')
    return dst


def build(arm):
    root = work()
    hyper = hyper_copy()
    folder = root/('probe'+arm)
    shutil.copytree(root/arm,folder)
    with (folder/'Cargo.toml').open('a') as f:
        print('\n[patch.crates-io]\nhyper = { path = "../hyper16" }',file=f)
    src = folder/'src'

    def mark(file,label,expr):
        edit(src/(file+'.rs'),expr,'{ hyper::m16::hit('+str(FIELDS.index(label))+',1); '+expr+' }')

    mark('server/data','host_parse','h.to_str().ok()?.parse::<Authority>().ok()')
    mark('route','route_parts','req.into_parts()')
    mark('proxy','forward','forward_headers(&mut req, peer, tls, ws, auth)')
    if arm=='B':
        # Count actual removals in the shared request/response/trailer filter.
        # Prove the old expressions have disappeared before recording zeros.
        mark('proxy','fixed_hop_removals','headers.remove(name)')
        for file,old in [('proxy','req.uri().path_and_query().cloned()'),
                         ('server/data','std::mem::replace(res.body_mut(), full(""))'),
                         ('server/data','Box::pin(sleep(idle))'),
                         ('server/data','state: self.clone()')]:
            if old in (src/(file+'.rs')).read_text():
                raise ValueError(old)
    else:
        edit(src/'proxy.rs','"http2-settings",\n    ] {\n        headers.remove(name);',
             '"http2-settings",\n    ] {\n        hyper::m16::hit(12,1);\n        headers.remove(name);')
        mark('proxy','path_clone','req.uri().path_and_query().cloned()')
        mark('server/data','response_placeholder','std::mem::replace(res.body_mut(), full(""))')
        mark('server/data','boxed_server_timer','Box::pin(sleep(idle))')
        mark('server/data','access_clone','self.clone()')
    mark('proxy','retry_deadline','Instant::now() + Duration::from_millis(self.config.retry_budget_ms)')
    # Cargo updates only the private path source for Hyper. Other versions are immutable.
    before = tomllib.loads((folder/'Cargo.lock').read_text())
    subprocess.run(['cargo','tree','--offline','--depth','0'],cwd=folder,check=True)
    after = tomllib.loads((folder/'Cargo.lock').read_text())
    for pkg in before['package']:
        if pkg['name']=='hyper':
            pkg.pop('source')
            pkg.pop('checksum')
    if before!=after:
        raise ValueError('diagnostic dependency drift')
    subprocess.run(['cargo','build','--locked','--offline','--release'],cwd=folder,check=True)
    shutil.copyfile(os.environ['KUBIO'],root/(arm+'clock'))
    (root/(arm+'clock')).chmod(0o700)
    print({str(p.relative_to(hyper)):digest(p) for p in [hyper/'src/m16.rs',hyper/'src/proto/h1/io.rs']},
          digest(root/(arm+'clock')))


if __name__=='__main__':
    build(sys.argv[1])
