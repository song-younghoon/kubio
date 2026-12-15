"""Instrument private locked dependency copies only. Never link probes into score builds."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

from m8 import HERE, work
from m16_probe import edit

IO = ('read_poll read_ok read_bytes reserve reserve_bytes flush writev_poll writev_ok '
      'writev_bytes writev_single flat_poll read_capacity').split()
FIELDS = ('checkout immediate handoff dial dial_ok dial_err background connect_won full expired '
          'stale not_ready returned closed slot release incoming_pending incoming_data '
          'response_pending suppressed').split() + [role+'_'+field for role in ('down','up') for field in IO]


def instrument(root):
    registry = Path(os.environ['CARGO_HOME'])/'registry/src'
    for crate in ('hyper-1.13.1','hyper-util-0.1.22'):
        src, = registry.glob('*/'+crate)
        shutil.copytree(src,root/crate)
    h = root/'hyper-1.13.1/src'
    shutil.copyfile(HERE/'m17_probe.rs',h/'m17.rs')
    with (h/'lib.rs').open('a') as f:
        print('\n#[doc(hidden)]\npub mod m17;',file=f)
    io = h/'proto/h1/io.rs'
    edit(io,'    read_buf: BytesMut,','    gauge: crate::m17::Capacity,\n    read_buf: BytesMut,')
    edit(io,'read_buf: BytesMut::with_capacity(0),','gauge: Default::default(), read_buf: BytesMut::with_capacity(0),')
    edit(io,'self.read_buf.reserve(next);','''crate::m17::hit(crate::m17::role::<T>()+3,1);
            crate::m17::hit(crate::m17::role::<T>()+4,next);
            self.read_buf.reserve(next);''')
    edit(io,'let dst = unsafe { self.read_buf.chunk_mut()', '''let base = crate::m17::role::<T>();
        self.gauge.update(base, self.read_buf.capacity());
        crate::m17::hit(base,1);
        let dst = unsafe { self.read_buf.chunk_mut()''')
    edit(io,'self.read_buf_strategy.record(n);','''crate::m17::hit(base+1,1);
                crate::m17::hit(base+2,n);
                self.read_buf_strategy.record(n);''')
    edit(io,'if self.flush_pipeline && !self.read_buf.is_empty() {','''let base = crate::m17::role::<T>();
        self.gauge.update(base, self.read_buf.capacity());
        crate::m17::hit(base+5,1);
        if self.flush_pipeline && !self.read_buf.is_empty() {''')
    edit(io,'ready!(Pin::new(&mut self.io).poll_write_vectored(cx, &iovs[..len]))?', '''crate::m17::hit(base+6,1);
                    let wrote = ready!(Pin::new(&mut self.io).poll_write_vectored(cx, &iovs[..len]))?;
                    crate::m17::hit(base+7,1);
                    crate::m17::hit(base+8,wrote);
                    if len==1 {crate::m17::hit(base+9,1);}
                    wrote''')
    edit(io,'let n = ready!(Pin::new(&mut self.io).poll_write(cx,', '''crate::m17::hit(crate::m17::role::<T>()+10,1);
            let n = ready!(Pin::new(&mut self.io).poll_write(cx,''')
    legacy = root/'hyper-util-0.1.22/src/client/legacy'
    pool,client = legacy/'pool.rs',legacy/'client.rs'
    for path,key,pattern in [
        (client,'checkout','let checkout = self.pool.checkout(pool_key.clone());'),
        (client,'background','let bg = connecting'),
        (pool,'full','trace!("max idle per host for'),
        (pool,'expired','trace!("removing expired connection'),
        (pool,'stale','trace!("removing closed connection'),
        (client,'not_ready','let on_idle = poll_fn'),
        (pool,'returned','inner.put(self.key.clone(), value, &pool);'),
        (pool,'closed','// If we *already* know'),
    ]:
        edit(path,pattern,f'hyper::m17::hit({FIELDS.index(key)},1); '+pattern)
    edit(client,'Either::Right((Ok(connected), _checkout)) => Ok(connected),',
         'Either::Right((Ok(connected), _checkout)) => {hyper::m17::hit(7,1); Ok(connected)},')
    edit(pool,'if let Some(pooled) = ready!(self.poll_waiter(cx)?) {',
         'if let Some(pooled) = ready!(self.poll_waiter(cx)?) {hyper::m17::hit(2,1);')
    edit(pool,'if let Some(pooled) = self.checkout(cx) {',
         'if let Some(pooled) = self.checkout(cx) {hyper::m17::hit(1,1);')
    # One invocation is a logical connector attempt including any DNS/TLS work.
    edit(client,'let dst = domain_as_uri(pool_key);','hyper::m17::hit(3,1); let dst = domain_as_uri(pool_key);')
    edit(client,'.map_err(|src| e!(Connect, src))','.map_err(|src| {hyper::m17::hit(5,1); e!(Connect, src)})')
    edit(client,'let connected = io.connected();','hyper::m17::hit(4,1); let connected = io.connected();')


def build(arm):
    root = work()
    if arm=='A':
        instrument(root)
    else:
        edit(root/'hyper-1.13.1/src/m17.rs','name.contains("MaybeHttpsStream")',
             'name.contains("MaybeHttpsStream") || name.contains("proxy::wire::Wire")')
    folder = root/('probe'+arm)
    shutil.copytree(root/arm,folder)
    with (folder/'Cargo.toml').open('a') as f:
        print('\n[patch.crates-io]\nhyper={path="../hyper-1.13.1"}\nhyper-util={path="../hyper-util-0.1.22"}',file=f)
    src = folder/'src'
    fields = ''.join(f'("m17_{key}",hyper::m17::read({i})),\n' for i,key in enumerate(FIELDS))
    edit(src/'server/admin.rs','let mut fields = vec![','let mut fields = vec!['+fields)
    edit(src/'proxy.rs','Some(Lease {','hyper::m17::hit(14,1); Some(Lease {')
    edit(src/'proxy.rs','drop(self.slot.take());','drop(self.slot.take());hyper::m17::hit(15,1);')
    trans=src/'proxy/transport.rs'
    if arm=='A':
        edit(trans,'let idle = self.idle;', 'hyper::m17::hit(16,1); let idle = self.idle;')
        edit(trans,'self.timer = None;', 'hyper::m17::hit(17,1); self.timer = None;')
    else:
        edit(trans,'if this.timer.is_none() {','hyper::m17::hit(16,1); if this.timer.is_none() {')
        edit(trans,'this.timer.set(None);','hyper::m17::hit(17,1); this.timer.set(None);')
        edit(trans,'// Only the detached connector','hyper::m17::hit(19,1); // Only the detached connector')
    edit(src/'server/data.rs','if let Poll::Ready(Some(Ok(frame))) = &next {',
         'if next.is_pending(){hyper::m17::hit(18,1);} if let Poll::Ready(Some(Ok(frame))) = &next {')
    before = tomllib.loads((folder/'Cargo.lock').read_text())
    subprocess.run(['cargo','tree','--offline','--depth','0'],cwd=folder,check=True)
    after = tomllib.loads((folder/'Cargo.lock').read_text())
    for pkg in before['package']:
        if pkg['name'] in ('hyper','hyper-util'):
            pkg.pop('source')
            pkg.pop('checksum')
    if before!=after:
        raise ValueError('diagnostic dependency drift')
    subprocess.run(['cargo','build','--locked','--offline','--release'],cwd=folder,check=True)
    shutil.copyfile(os.environ['KUBIO'],root/(arm+'clock'))
    (root/(arm+'clock')).chmod(0o700)


if __name__=='__main__':
    build(sys.argv[1])
