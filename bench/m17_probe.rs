// Diagnostic only. Separate relaxed counters, observed via the existing status socket.
use std::sync::atomic::{AtomicU64, Ordering::Relaxed};

#[repr(align(64))]
struct Slot(AtomicU64);

static COUNTS: [Slot; 56] = [const { Slot(AtomicU64::new(0)) }; 56];

pub fn hit(index: usize, count: usize) {
    COUNTS[index].0.fetch_add(count as u64, Relaxed);
}

pub fn read(index: usize) -> u64 {
    COUNTS[index].0.load(Relaxed)
}

pub fn role<T>() -> usize {
    let name = std::any::type_name::<T>();
    if name.contains("Admitted") {
        20
    } else if name.contains("MaybeHttpsStream") {
        32
    } else {
        44
    }
}

// Reports the capacity of the writable view, not the size of backing allocations.
#[derive(Default, Debug)]
pub struct Capacity(usize, usize);

impl Capacity {
    pub fn update(&mut self, base: usize, current: usize) {
        if current != self.1 {
            let slot = &COUNTS[base + 11].0;
            if current < self.1 {
                slot.fetch_sub((self.1 - current) as u64, Relaxed);
            } else {
                slot.fetch_add((current - self.1) as u64, Relaxed);
            }
            self.0 = base;
            self.1 = current;
        }
    }
}

impl Drop for Capacity {
    fn drop(&mut self) {
        self.update(self.0, 0);
    }
}
