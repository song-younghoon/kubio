"""Construct the exact M17 two-factor design and optional private counter builds."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tomllib

from m8 import HERE, work
from m8_report import require
from m15 import sources
from m16_probe import edit
from m16_verify import apply
from m17_report import read

FIELDS = ('lookup', 'immediate', 'handoff', 'dial', 'yielded', 'suppressed', 'attempt',
          'success', 'failure', 'won', 'overflow', 'background')


def prepare():
    root = work()
    old = HERE/'results/m17'
    prior = read(old/'primary.json')['meta']['sources']
    for arm in 'AB':
        require(sources(root/arm)==prior[arm], 'wrong M17 '+arm)
    # Notify elision changes lease bookkeeping, not speculative connect policy.
    # Keep it in T. C changes transport.rs only.
    shutil.copyfile(root/'B/src/proxy.rs', root/'T/src/proxy.rs')
    path = 'src/proxy/transport.rs'
    a = (root/'A'/path).read_text()
    b = (root/'B'/path).read_text()
    c = b[:b.index('pin_project_lite::pin_project!')] + a[a.index('pub(super) struct StreamingBody'):] + b[b.index('\n#[cfg(test)]'):]
    c = c.replace('super::wire::Wire;', '<HttpsConnector<HttpConnector> as Service<Uri>>::Response;')
    c = c.replace('pending.await.map(Into::into)', 'pending.await')
    (root/'C'/path).write_text(c)
    for arm in 'CT':
        subprocess.run(['cargo', 'fmt', '--all'], cwd=root/arm, check=True)
    for a,b,patch in [('A','C','connect'),('A','T','transfer'),('T','B','connect-on-transfer')]:
        dest = Path(sys.argv[2])/(patch+'.patch')
        with dest.open('xb') as out:
            result = subprocess.run(['git','diff','--no-index','--src-prefix=','--dst-prefix=',a,b],
                                    cwd=root,stdout=out)
            require(result.returncode==1,'diff '+patch)


def counters():
    root = work()
    name = 'hyper-util-0.1.22'
    src, = Path(os.environ['CARGO_HOME']).glob('registry/src/*/'+name)
    base = root/name
    shutil.copytree(src,base)
    with (base/'src/lib.rs').open('a') as out:
        out.write("""
#[doc(hidden)]
pub mod m18 {
    use std::sync::atomic::{AtomicU64,Ordering::Relaxed};
    #[repr(align(64))]
    struct Count(AtomicU64);
    static DATA:[Count; 12]=[const {Count(AtomicU64::new(0))};12];
    pub fn inc(index:usize) { DATA[index].0.fetch_add(1,Relaxed); }
    pub fn read(index:usize) -> u64 { DATA[index].0.load(Relaxed) }
}
""")
    legacy = base/'src/client/legacy'
    client, pool, tcp = legacy/'client.rs', legacy/'pool.rs', legacy/'connect/http.rs'
    for file, pattern, name in [
        (client,'let checkout = self.pool.checkout(pool_key.clone());','lookup'),
        (client,'let dst = domain_as_uri(pool_key);','dial'),
        (client,'let bg = connecting','background'),
        (client,'let connected = io.connected();','success'),
        (pool,'trace!("max idle per host for','overflow'),
        (tcp,'match connect(&addr, config, self.connect_timeout)?.await {','attempt'),
    ]:
        edit(file,pattern,f'crate::m18::inc({FIELDS.index(name)}); '+pattern)
    for pattern, name in [('if let Some(pooled) = ready!(self.poll_waiter(cx)?) {','handoff'),
                          ('if let Some(pooled) = self.checkout(cx) {','immediate')]:
        edit(pool,pattern,pattern+f'crate::m18::inc({FIELDS.index(name)});')
    edit(client,'Either::Right((Ok(connected), _checkout)) => Ok(connected),',
         'Either::Right((Ok(connected), _checkout)) => {crate::m18::inc(9); Ok(connected)},')
    edit(client,'.map_err(|src| e!(Connect, src))','.map_err(|src| {crate::m18::inc(8); e!(Connect, src)})')


def probe(arm):
    root = work()
    target = root/('probe'+arm)
    shutil.copytree(root/arm,target)
    with (target/'Cargo.toml').open('a') as out:
        out.write('\n[patch.crates-io]\nhyper-util = { path = "../hyper-util-0.1.22" }\n')
    fields = ''.join(f'("m18_{name}", hyper_util::m18::read({i})),\n' for i,name in enumerate(FIELDS))
    edit(target/'src/server/admin.rs','let mut fields = vec![','let mut fields = vec!['+fields)
    if arm in 'CB':
        t = target/'src/proxy/transport.rs'
        edit(t,'tokio::task::yield_now().await;', 'hyper_util::m18::inc(4); tokio::task::yield_now().await;')
        edit(t,'// Only the detached connector','hyper_util::m18::inc(5); // Only the detached connector')
    lock = target/'Cargo.lock'
    expected = tomllib.loads(lock.read_text())
    for pkg in expected['package']:
        if pkg['name']=='hyper-util':
            del pkg['checksum'],pkg['source']
    subprocess.run(['cargo','tree','--offline','--depth','0'],cwd=target,check=True)
    require(tomllib.loads(lock.read_text())==expected,'dependency drift')
    build('probe'+arm,arm+'clock')


def build(folder, binary):
    path = work()/binary
    require(not path.exists(), 'new binary only')
    # Copies of the same package can share Cargo's fingerprint. Recompile each arm.
    for rs in (work()/folder/'src').rglob('*.rs'):
        rs.touch()
    subprocess.run(['cargo','build','--offline','--release','--locked'],cwd=work()/folder,check=True)
    shutil.copy2(os.environ['KUBIO'],path)


if __name__ == '__main__':
    if sys.argv[1]=='prepare':
        prepare()
    elif sys.argv[1]=='diag':
        for arm in 'CT':
            build(arm,arm+'18')
        counters()
        for arm in 'ACTB':
            probe(arm)
    else:
        require(sys.argv[1] in ('X','Y'),'unknown product')
        build(sys.argv[1],sys.argv[1]+'18')
