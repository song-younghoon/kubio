"""Build instrumentation from a throwaway copy. Do not modify either scored source."""
from pathlib import Path
import os
import shutil
import sys

root = Path(os.environ['KUBIO_WORK'])
arm, = sys.argv[1:]
assert arm in ('A', 'B')
base = root/('probe'+arm)
shutil.copytree(root/arm,base)
shutil.copyfile(Path(__file__).with_suffix('.rs'),base/'src/probe.rs')


def replace(path, old, new):
    file = base/path
    text = file.read_text()
    if text.count(old)!=(2 if old=='self.select()' else 1):
        raise ValueError(old)
    file.write_text(text.replace(old,new))


def measure(file, index, expr):
    replace('src/'+file+'.rs',expr,f'crate::probe::measure({index}, || {expr})')


replace('Cargo.toml','["fs","process"]','["fs","process","time"]')
replace('src/main.rs','fn main() -> ExitCode','mod probe;\nfn main() -> ExitCode')
measure('server/data',0,'host(&req)')
measure('route',1,'''safe_path(parts.uri.path())
        .and_then(|path| site.routes.iter().find(|r| r.matches(&parts, &path)))''')
measure('proxy',2,'forward_headers(&mut req, peer, tls, ws, auth)')
measure('proxy',3,'peer.ip().to_string().parse().unwrap()')
measure('proxy',4,'self.select()')
measure('proxy',5,'target.route(&mut request)')
replace('src/proxy.rs','''strip_hop(res.headers_mut());
                    return res.map''','''crate::probe::measure(6, || strip_hop(res.headers_mut()));
                    return res.map''')
