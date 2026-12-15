//! Nonblocking admission and one-way retirement shared by all HTTP versions.
use std::sync::{
    Arc,
    atomic::{
        AtomicBool, AtomicUsize,
        Ordering::{Acquire, Release},
    },
};
use tokio::sync::Notify;

// There is no wait list here. A pool's bounded queue owns its own Notify.
// Only a successful decrement can create a permit; it cannot be cloned.
pub(crate) struct Slots(AtomicUsize);
pub(crate) struct Permit {
    slots: Arc<Slots>,
}

impl Slots {
    pub(crate) fn new(limit: usize) -> Arc<Self> {
        Arc::new(Self(AtomicUsize::new(limit)))
    }

    pub(crate) fn available_permits(&self) -> usize {
        self.0.load(Acquire)
    }

    pub(crate) fn try_acquire(self: &Arc<Self>) -> Option<Permit> {
        self.0
            .fetch_update(Acquire, Acquire, |left| left.checked_sub(1))
            .ok()?;
        Some(Permit {
            slots: self.clone(),
        })
    }
}

impl Drop for Permit {
    fn drop(&mut self) {
        self.slots.0.fetch_add(1, Release);
    }
}

// A single configuration generation has no children and never becomes live again.
#[derive(Default)]
pub(crate) struct Retirement {
    retired: AtomicBool,
    when: std::sync::OnceLock<tokio::time::Instant>,
    waiters: Notify,
}

impl Retirement {
    pub(crate) fn cancel(&self) {
        self.when.get_or_init(tokio::time::Instant::now);
        self.retired.store(true, Release);
        self.waiters.notify_waiters();
    }

    pub(crate) async fn expire(&self, grace: std::time::Duration) {
        self.cancelled().await;
        tokio::time::sleep_until(*self.when.get().unwrap() + grace).await;
    }

    pub(crate) async fn cancelled(&self) {
        // notified() observes notify_waiters() since creation, even before
        // its first poll. A cancellation before creation is in the flag.
        let event = self.waiters.notified();
        if !self.retired.load(Acquire) {
            event.await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{sync::Barrier, time::Duration};

    #[test]
    fn exact_cap_with_simultaneous_acquisition_and_reuse() {
        let slots = Slots::new(4);
        let barrier = Barrier::new(12);
        std::thread::scope(|s| {
            let tasks: Vec<_> = (0..12)
                .map(|_| {
                    s.spawn(|| {
                        barrier.wait();
                        let permit = slots.try_acquire();
                        barrier.wait();
                        let admitted = permit.is_some();
                        drop(permit);
                        usize::from(admitted)
                    })
                })
                .collect();
            assert_eq!(
                tasks.into_iter().map(|t| t.join().unwrap()).sum::<usize>(),
                4
            );
        });
        assert_eq!(slots.available_permits(), 4);
        assert!(Slots::new(0).try_acquire().is_none());
    }

    #[tokio::test]
    async fn termination_reaches_pending_and_late_streams() {
        let old = Arc::new(Retirement::default());
        let new = Retirement::default();
        let slots = Slots::new(2);
        let mut streams = vec![];
        for _ in 0..2 {
            let old = old.clone();
            let permit = slots.try_acquire().unwrap();
            streams.push(tokio::spawn(async move {
                old.cancelled().await;
                drop(permit);
            }));
        }
        tokio::task::yield_now().await;
        assert!(slots.try_acquire().is_none());
        streams[0].abort();
        assert!(streams.remove(0).await.unwrap_err().is_cancelled());
        assert_eq!(slots.available_permits(), 1);
        old.cancel();
        tokio::time::timeout(Duration::from_secs(1), async {
            streams.remove(0).await.unwrap();
            old.cancelled().await;
        })
        .await
        .unwrap();
        assert_eq!(slots.available_permits(), 2);
        assert!(!new.retired.load(Acquire));
    }
}
