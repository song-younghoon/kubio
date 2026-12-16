//! Volatile, process-wide sequence. Only the monitor writes, under the book
//! lock. A reader pins at most CAPACITY immutable facts, never TLS materials.
use super::risk::{Clock, Risk};
use serde::{Deserialize, Serialize};
use std::{collections::VecDeque, sync::Arc, time::Instant};

pub const CAPACITY: usize = 256;

#[derive(Serialize, Deserialize, Clone, Copy, PartialEq, Eq, Debug)]
#[serde(rename_all = "snake_case")]
pub enum Trigger {
    Clock,
    ManualReload,
    AutomaticPublish,
    Job,
    PolicyChange,
    Install,
    Reload,
    Removed,
    TlsOff,
    Unknown,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Event {
    pub run_id: Box<str>,
    pub seq: u64,
    pub at_ms: i64,
    pub elapsed_ms: u64,
    pub host: Box<str>,
    pub generation: u64,
    pub site: usize,
    pub identity: u64,
    pub source: Box<str>,
    pub version: u64,
    #[serde(deserialize_with = "Option::deserialize")]
    pub previous: Option<Risk>,
    pub risk: Risk,
    pub previous_reasons: Box<[Box<str>]>,
    pub risk_reasons: Box<[Box<str>]>,
    pub trigger: Trigger,
    #[serde(deserialize_with = "Option::deserialize")]
    pub ended_in_generation: Option<u64>,
    #[serde(deserialize_with = "Option::deserialize")]
    pub available: Option<bool>,
    #[serde(deserialize_with = "Option::deserialize")]
    pub not_after: Option<i64>,
    #[serde(deserialize_with = "Option::deserialize")]
    pub remaining_seconds: Option<i64>,
    #[serde(deserialize_with = "Option::deserialize")]
    pub retry_margin_seconds: Option<i64>,
    #[serde(deserialize_with = "Option::deserialize")]
    pub failure_stage: Option<Box<str>>,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Snapshot<T> {
    pub version: u8,
    pub run_id: Box<str>,
    pub capacity: usize,
    #[serde(deserialize_with = "Option::deserialize")]
    pub oldest: Option<u64>,
    pub latest: u64,
    pub overwritten: u64,
    pub events: Vec<T>,
}

#[derive(Clone)]
pub(super) struct History {
    start: Instant,
    run_id: Box<str>,
    latest: u64,
    rows: VecDeque<Arc<Event>>,
}

fn run_id() -> Box<str> {
    // A correlation identifier only. Never used to grant access.
    format!("{:032x}", fastrand::u128(..)).into()
}

impl Default for History {
    fn default() -> Self {
        Self {
            start: Instant::now(),
            run_id: run_id(),
            latest: 0,
            rows: VecDeque::with_capacity(CAPACITY),
        }
    }
}

impl History {
    pub(super) fn record(&mut self, clock: Clock, make: impl FnOnce(Box<str>, u64, u64) -> Event) {
        if self.latest == u64::MAX {
            // Never silently wrap a consumer's cursor. Roll the epoch so even
            // an old cursor at MAX gets an explicit unknown-sized gap.
            self.rows.clear();
            self.run_id = run_id();
            self.latest = 0;
        }
        self.latest += 1;
        if self.rows.len() == CAPACITY {
            self.rows.pop_front();
        }
        let elapsed = clock.tick.saturating_duration_since(self.start);
        let row = make(
            self.run_id.clone(),
            self.latest,
            elapsed.as_millis().min(u64::MAX as u128) as u64,
        );
        self.rows.push_back(Arc::new(row));
    }

    pub(super) fn encode(&self) -> String {
        let snap = Snapshot {
            version: 1,
            run_id: self.run_id.clone(),
            capacity: CAPACITY,
            oldest: self.rows.front().map(|e| e.seq),
            latest: self.latest,
            overwritten: self.latest.saturating_sub(CAPACITY as u64),
            events: self.rows.iter().map(Arc::as_ref).collect(),
        };
        let mut wire = String::from("OK\n");
        wire.push_str(&serde_json::to_string(&snap).unwrap());
        wire.push('\n');
        wire
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn longest(run_id: Box<str>, seq: u64, elapsed_ms: u64) -> Event {
        // Conservative: even impossible combinations of the longest strings,
        // negative timestamps and widest unsigned fields fit the wire cap.
        let label = "a".repeat(63);
        let host = format!("*.{label}.{label}.{label}.{}", "z".repeat(61));
        assert_eq!(host.len(), 255);
        assert!(crate::config::domain(&host[2..]));
        let list = || {
            (0..4)
                .map(|_| Box::from("retry_at_or_after_expiry"))
                .collect()
        };
        Event {
            run_id,
            seq,
            elapsed_ms,
            host: host.into(),
            site: usize::MAX,
            generation: u64::MAX,
            identity: (1 << 53) - 1,
            source: "manual".into(),
            version: u64::MAX,
            previous: Some(Risk::Unavailable),
            risk: Risk::Unmonitored,
            previous_reasons: list(),
            risk_reasons: list(),
            at_ms: i64::MIN,
            trigger: Trigger::AutomaticPublish,
            ended_in_generation: Some(u64::MAX),
            available: Some(false),
            not_after: Some(i64::MIN),
            remaining_seconds: Some(i64::MIN),
            retry_margin_seconds: Some(i64::MIN),
            failure_stage: Some("authorization".into()),
        }
    }

    #[test]
    fn snapshot_bounds_and_sequence_rollover() {
        let mut h = History {
            latest: u64::MAX - CAPACITY as u64,
            ..History::default()
        };
        let clock = Clock::read();
        for _ in 0..CAPACITY {
            h.record(clock, |id, n, _| longest(id, n, u64::MAX));
        }
        let pinned = h.clone();
        let wire = pinned.encode().len();
        let mut per = size_of::<Event>() + size_of::<Arc<Event>>() + 2 * size_of::<usize>();
        per += 255 + 32 + 6 + 13 + 8 * (size_of::<Box<str>>() + "retry_at_or_after_expiry".len());
        let bytes = size_of::<History>() + 32 + CAPACITY * per;
        println!(
            "history_bounds wire={wire} payload={bytes} event_struct={} capacity={CAPACITY}",
            size_of::<Event>()
        );
        assert!(wire < 1024 * 1024 && bytes < 512 * 1024);
        h.record(clock, longest);
        assert_ne!(h.run_id, pinned.run_id);
        assert_eq!(pinned.rows.len(), CAPACITY);
        assert_eq!(pinned.rows.back().unwrap().seq, u64::MAX);
        assert_eq!((h.latest, h.rows.len()), (1, 1));
    }

    #[test]
    fn equal_and_reversed_wall_times_do_not_reorder_events() {
        let mut h = History::default();
        for (i, ms) in [11, 11, -100].into_iter().enumerate() {
            let clock = Clock {
                ms,
                utc: ms.div_euclid(1000),
                tick: h.start + std::time::Duration::from_millis(i as u64),
            };
            h.record(clock, |id, n, t| Event {
                at_ms: ms,
                ..longest(id, n, t)
            });
        }
        assert_eq!(
            h.rows
                .iter()
                .map(|e| (e.seq, e.at_ms, e.elapsed_ms))
                .collect::<Vec<_>>(),
            [(1, 11, 0), (2, 11, 1), (3, -100, 2)]
        );
    }
}
