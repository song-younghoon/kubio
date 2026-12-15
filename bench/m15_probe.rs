// Profiling copy only. Synchronous slices never span an await. Separate the
// sample offsets to avoid charging a child clock read to the sampled parent.
use rustix::time::{ClockId, clock_gettime};
use std::cell::Cell;

#[derive(Copy, Clone, Default, serde::Serialize)]
struct Count {
    calls: u64,
    samples: u64,
    gross_ns: u64,
    empty_ns: u64,
}

const LABELS: [&str; 7] = [
    "host", "route", "request_headers", "peer_value", "select", "target_uri", "response_strip",
];
struct Log([Cell<Count>; LABELS.len()]);
thread_local! {
    static LOG: Log = Log(Default::default());
}

impl Drop for Log {
    fn drop(&mut self) {
        let rows: std::collections::BTreeMap<_, _> =
            LABELS.into_iter().zip(self.0.each_ref().map(Cell::get)).collect();
        let path = format!("thread-{:?}.json", std::thread::current().id());
        std::fs::write(path, serde_json::to_vec(&rows).unwrap()).unwrap();
    }
}

fn cpu_ns() -> u64 {
    let t = clock_gettime(ClockId::ThreadCPUTime);
    t.tv_sec as u64 * 1_000_000_000 + t.tv_nsec as u64
}

#[inline]
pub fn measure<T>(index: usize, f: impl FnOnce() -> T) -> T {
    LOG.with(|log| {
        let slot = &log.0[index];
        let mut count = slot.get();
        count.calls += 1;
        if count.calls % 64 != index as u64 {
            slot.set(count);
            return f();
        }
        let a = cpu_ns();
        let b = cpu_ns();
        let result = std::hint::black_box(f());
        let c = cpu_ns();
        count.samples += 1;
        count.empty_ns += b - a;
        count.gross_ns += c - b;
        slot.set(count);
        result
    })
}
