// Diagnostic builds only. No locks on the request path or timers spanning awaits.
use std::cell::Cell;

struct Log([Cell<u64>; 18]);

thread_local! {
    static LOG: Log = Log(Default::default());
}

impl Drop for Log {
    fn drop(&mut self) {
        let file = format!("thread-{:?}.json", std::thread::current().id());
        std::fs::write(file, format!("{:?}", self.0.each_ref().map(Cell::get))).unwrap();
    }
}

pub fn role<T>() -> usize {
    let name = std::any::type_name::<T>();
    if name.contains("Admitted") {
        0
    } else if name.contains("MaybeHttpsStream") {
        1
    } else {
        2
    }
}

pub fn hit(index: usize, n: u64) {
    LOG.with(|log| {
        let slot = &log.0[index];
        slot.set(slot.get() + n);
    });
}
