//! Mutable control state is never locked by requests. Gauges are sampled,
//! counters reconcile at a quiet boundary, and IDs only travel in logs.
use super::*;
use std::sync::{OnceLock, Weak, atomic::Ordering::Relaxed};

pub(super) static EVENTS: OnceLock<mpsc::WeakSender<data::Log>> = OnceLock::new();

pub(crate) fn certificate_event(value: serde_json::Value) -> bool {
    EVENTS.get().and_then(|tx| tx.upgrade()).is_some_and(|tx| {
        tx.try_send(data::Log::Certificate {
            value,
            queued: std::time::Instant::now(),
        })
        .is_ok()
    })
}

pub(crate) fn health_log(
    generation: u64,
    pool: usize,
    target: usize,
    healthy: bool,
    reason: &'static str,
) -> bool {
    EVENTS.get().and_then(|tx| tx.upgrade()).is_some_and(|tx| tx.try_send(data::Log::Event(
        serde_json::json!({"event":"health","generation":generation,"pool":pool,"target":target,"healthy":healthy,"reason":reason})
    )).is_ok())
}

pub(super) struct Old {
    pub token: Weak<crate::lifetime::Retirement>,
    pub slots: Vec<(Weak<crate::lifetime::Slots>, usize)>,
    pub pools: Vec<Weak<crate::proxy::Pool>>,
}
#[derive(Default)]
pub(super) struct Generations(pub Vec<Old>);

impl Generations {
    pub fn prune(&mut self) {
        self.0.retain(|old| {
            old.token.strong_count() != 0
                || old.slots.iter().any(|(slot, _)| slot.strong_count() != 0)
                || old.pools.iter().any(|p| p.strong_count() != 0)
        });
    }
}

#[derive(Default)]
pub(super) struct Drain {
    pub active: AtomicU64,
    pub completed: AtomicU64,
    pub forced: AtomicU64,
}

impl Drain {
    pub fn end(&self, draining: bool, forced: bool, complete: bool) {
        if draining && (forced || complete) {
            if forced {
                &self.forced
            } else {
                &self.completed
            }
            .fetch_add(1, Relaxed);
        }
    }
}

pub(crate) struct Session {
    state: Arc<State>,
    users: AtomicU64,
}
impl std::ops::Deref for Session {
    type Target = State;
    fn deref(&self) -> &State {
        &self.state
    }
}
impl Session {
    pub(crate) fn new(state: Arc<State>) -> Arc<Self> {
        Arc::new(Self {
            state,
            users: AtomicU64::new(0),
        })
    }
    pub(super) fn enter(&self) {
        if self.users.fetch_add(1, Relaxed) == 0 {
            self.stats.busy.fetch_add(1, Relaxed);
        }
    }
    pub(super) fn leave(&self) {
        if self.users.fetch_sub(1, Relaxed) == 1 {
            self.stats.busy.fetch_sub(1, Relaxed);
        }
    }
}

#[derive(Clone)]
pub(crate) struct TunnelTracker(pub(super) Arc<Session>);
pub(crate) struct TunnelGuard {
    session: Arc<Session>,
    forced: bool,
    timeout: bool,
}
impl TunnelTracker {
    pub fn open(&self) -> TunnelGuard {
        self.0.enter();
        self.0.stats.ws.active.fetch_add(1, Relaxed);
        TunnelGuard {
            session: self.0.clone(),
            forced: false,
            timeout: false,
        }
    }
}
impl TunnelGuard {
    pub fn force(&mut self) {
        self.forced = true;
    }
    pub fn timeout(&mut self) {
        self.timeout = true;
    }
}
impl Drop for TunnelGuard {
    fn drop(&mut self) {
        let stats = &self.session.stats;
        if self.timeout {
            stats.ws_timeouts.fetch_add(1, Relaxed);
        }
        stats.ws.end(
            self.session.deadline.get().is_some(),
            self.forced || self.session.forced(),
            !self.timeout,
        );
        stats.ws.active.fetch_sub(1, Relaxed);
        self.session.leave();
    }
}
pub(super) const BUCKETS: [u64; 7] = [100, 500, 1000, 5000, 10000, 100000, 1000000];
impl State {
    pub(crate) fn refuse(&self) {
        self.stats.refused.fetch_add(1, Relaxed);
    }
    pub(super) fn forced(&self) -> bool {
        self.deadline
            .get()
            .is_some_and(|end| tokio::time::Instant::now() >= *end)
    }
    pub(super) fn event(&self, value: serde_json::Value) {
        if self.log.try_send(data::Log::Event(value)).is_err() {
            self.stats.dropped.fetch_add(1, Relaxed);
        }
    }
    pub(super) fn kinds(&self) -> [(&'static str, &Drain); 5] {
        let s = &self.stats;
        [
            ("http2", &s.h2),
            ("http3", &s.h3),
            ("grpc", &s.grpc),
            ("sse", &s.sse),
            ("websocket", &s.ws),
        ]
    }
}
