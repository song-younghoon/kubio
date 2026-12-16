//! One deadline loop per process. No timer retains a key, a service, or a retired generation.
//! Writers take the material lock before the book. The timer never locks a material.
use super::{
    Entry, Material, Service,
    risk::{Clock, Facts, Policy, Risk},
};
use crate::server::certificate_event;
use serde_json::json;
use std::{
    collections::HashMap,
    fmt::Write,
    sync::{
        Arc, Mutex, Weak,
        atomic::{AtomicU64, Ordering::Relaxed},
    },
    time::{Duration, Instant},
};
use tokio::sync::Notify;
use tokio_util::sync::CancellationToken;

static DROPPED: AtomicU64 = AtomicU64::new(0);
static LAG_US: AtomicU64 = AtomicU64::new(0);

// The single log writer may be blocked even before the queue fills.
static WRITING: Mutex<Option<Instant>> = Mutex::new(None);
pub(crate) fn write_started(queued: Instant) {
    *WRITING.lock().unwrap() = Some(queued);
}

pub(crate) fn write_finished(elapsed: Duration, ok: bool) {
    observed(elapsed, ok);
    *WRITING.lock().unwrap() = None;
}

fn observed(elapsed: Duration, ok: bool) {
    LAG_US.fetch_max(elapsed.as_micros().min(u64::MAX as u128) as u64, Relaxed);
    if !ok {
        DROPPED.fetch_add(1, Relaxed);
    }
}

fn log(event: serde_json::Value) {
    if !certificate_event(event) {
        DROPPED.fetch_add(1, Relaxed);
    }
}

#[derive(Clone)]
pub(super) struct Subscription {
    monitor: Weak<Monitor>,
    generation: u64,
    host: Arc<str>,
}

impl Subscription {
    pub fn changed(&self, material: &Material, phase: &str) {
        let Some(monitor) = self.monitor.upgrade() else {
            return;
        };
        let mut book = monitor.book.lock().unwrap();
        if book.generation != self.generation {
            return;
        }
        let Some(entry) = book.sites.get_mut(self.host.as_ref()) else {
            return;
        };
        let clock = Clock::read();
        // Detect a boundary that elapsed before the timer was scheduled again.
        entry.evaluate(&self.host, clock, &monitor);
        entry.facts = material.facts(entry.facts.source);
        log(
            json!({"event":"certificate_job","phase":phase,"host":self.host.as_ref(),
            "site":entry.site,"generation":self.generation,"version":entry.facts.version,
            "at":clock.utc,"at_ms":clock.ms}),
        );
        entry.evaluate(&self.host, clock, &monitor);
        monitor.wake.notify_one();
    }
}

struct Tracked {
    site: usize,
    generation: u64,
    identity: u64,
    facts: Facts,
    policy: Policy,
    last: Option<Risk>,
    next: Option<Instant>,
}

impl Tracked {
    fn evaluate(&mut self, host: &str, clock: Clock, monitor: &Monitor) {
        let a = self.facts.assess(clock, self.policy);
        self.next = a.wake.and_then(|delay| clock.tick.checked_add(delay));
        let previous = self.last.replace(a.risk);
        if previous == Some(a.risk) || (!a.risk.alarm() && !previous.is_some_and(Risk::alarm)) {
            return;
        }
        monitor.transitions[a.risk as usize].fetch_add(1, Relaxed);
        if a.risk == Risk::Normal {
            monitor.recoveries.fetch_add(1, Relaxed);
        }
        let remaining = self
            .facts
            .validity
            .map(|(_, end)| end.saturating_sub(clock.utc).max(0));
        log(
            json!({"event":"certificate_risk","host":host,"site":self.site,"generation":self.generation,
            "version":self.facts.version,"previous":previous,"risk":a.risk,"risk_reasons":a.risk_reasons,
            "action":a.action,"at":clock.utc,"at_ms":clock.ms,"remaining_seconds":remaining,
            "retry_margin_seconds":a.retry_margin_seconds}),
        );
    }
}

#[derive(Default)]
struct Book {
    generation: u64,
    sites: HashMap<String, Tracked>,
}

#[derive(Default)]
pub struct Monitor {
    book: Mutex<Book>,
    wake: Notify,
    transitions: [AtomicU64; 5],
    recoveries: AtomicU64,
}

impl Monitor {
    // Called inside the generation writer section, before new workers start.
    // Freeze the managed slots across the handoff so no old update can cross it.
    pub fn install(
        self: &Arc<Self>,
        generation: u64,
        service: Option<&Service>,
        names: &[String],
        policy: Policy,
        activate: impl FnOnce(),
    ) {
        let bundle = service.map(|t| t.resolver.bundle.load());
        let mut managed = HashMap::new();
        if let Some(t) = service {
            for (host, entry) in &t.resolver.names {
                if let Entry::Managed(source, slot) = entry {
                    managed.insert(host, (*source, slot.write().unwrap()));
                }
            }
        }
        let mut book = self.book.lock().unwrap();
        let mut old = std::mem::take(&mut book.sites);
        let clock = Clock::read();
        for (host, entry) in &mut old {
            if entry.next.is_some_and(|d| d <= clock.tick) {
                entry.evaluate(host, clock, self);
            }
        }
        activate();
        book.generation = generation;
        for (site, host) in names.iter().enumerate() {
            let facts = if let Some((source, material)) = managed.get_mut(host) {
                material.subscription = Some(Subscription {
                    monitor: Arc::downgrade(self),
                    generation,
                    host: host.as_str().into(),
                });
                material.facts(source)
            } else if let Some(Entry::Manual(i)) = service.and_then(|t| t.resolver.names.get(host))
            {
                bundle.as_ref().unwrap()[*i].facts("manual")
            } else {
                continue;
            };
            let prior = old.remove(host);
            let mut entry = Tracked {
                site,
                generation,
                facts,
                policy,
                next: None,
                identity: prior
                    .as_ref()
                    .map_or_else(|| fastrand::u64(1..(1 << 53)), |e| e.identity),
                last: prior.and_then(|e| e.last),
            };
            entry.evaluate(host, clock, self);
            book.sites.insert(host.clone(), entry);
        }
        for (host, entry) in old {
            log(
                json!({"event":"certificate_unmonitored","host":host,"site":entry.site,"generation":generation,
                "previous_generation":entry.generation,"version":entry.facts.version,"previous":entry.last,
                "at":clock.utc,"at_ms":clock.ms}),
            );
        }
        self.wake.notify_one();
    }

    pub fn manual<T>(&self, service: &Service, publish: impl FnOnce() -> T) -> T {
        let mut book = self.book.lock().unwrap();
        let result = publish();
        let bundle = service.resolver.bundle.load();
        let clock = Clock::read();
        for (host, entry) in &mut book.sites {
            if let Some(Entry::Manual(i)) = service.resolver.names.get(host) {
                entry.evaluate(host, clock, self);
                entry.facts = bundle[*i].facts("manual");
                entry.evaluate(host, clock, self);
            }
        }
        self.wake.notify_one();
        result
    }

    pub fn identities(&self, names: &[String]) -> Vec<u64> {
        let book = self.book.lock().unwrap();
        names
            .iter()
            .map(|n| book.sites.get(n).map_or(0, |e| e.identity))
            .collect()
    }

    pub async fn run(self: Arc<Self>, stop: CancellationToken) {
        // Resample UTC periodically even when the next deadline is far away.
        const RECHECK: Duration = Duration::from_secs(30);
        let mut resync = Instant::now();
        loop {
            let next = {
                let mut book = self.book.lock().unwrap();
                let clock = Clock::read();
                let recheck = clock.tick >= resync;
                if recheck {
                    resync = clock.tick + RECHECK;
                }
                let mut next = resync;
                for (host, entry) in &mut book.sites {
                    if recheck || entry.next.is_some_and(|d| d <= clock.tick) {
                        if let Some(d) = entry.next {
                            observed(clock.tick.saturating_duration_since(d), true);
                        }
                        entry.evaluate(host, clock, &self);
                    }
                    if let Some(d) = entry.next {
                        next = next.min(d);
                    }
                }
                next
            };
            tokio::select! {
                biased;
                _=stop.cancelled()=>break,
                _=self.wake.notified()=>{},
                _=tokio::time::sleep_until(next.into())=>{},
            }
        }
    }

    pub fn metrics(&self, out: &mut String) {
        if let Some(start) = *WRITING.lock().unwrap() {
            observed(start.elapsed(), true);
        }
        out.push_str("# TYPE kubio_certificate_transitions_total counter\n");
        for (label, count) in ["normal", "warning", "critical", "unavailable", "preparing"]
            .iter()
            .zip(&self.transitions)
        {
            let _ = writeln!(
                out,
                "kubio_certificate_transitions_total{{risk=\"{label}\"}} {}",
                count.load(Relaxed)
            );
        }
        for (name, count) in [("recoveries", &self.recoveries), ("event_drops", &DROPPED)] {
            let _ = writeln!(
                out,
                "# TYPE kubio_certificate_{name}_total counter\nkubio_certificate_{name}_total {}",
                count.load(Relaxed)
            );
        }
        let _ = writeln!(
            out,
            "# TYPE kubio_certificate_observer_lag_seconds gauge\nkubio_certificate_observer_lag_seconds {}",
            LAG_US.load(Relaxed) as f64 / 1e6
        );
    }
}

pub(super) fn error(event: serde_json::Value) {
    log(event);
}
