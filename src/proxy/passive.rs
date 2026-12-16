//! Explicit rolling failures. One bounded history per target, independent
//! of the active probe's stamp. No timer tasks or dynamic metric labels.
use super::*;
use std::{
    collections::VecDeque,
    sync::{Mutex, MutexGuard},
};

pub(super) struct Policy {
    duration: Duration,
    limit: usize,
    statuses: Vec<u16>,
    latency: Option<Duration>,
    windows: Vec<Mutex<History>>,
}

#[derive(Default)]
struct History {
    // Sorted ascending, including repeated contributions from a single header.
    expires: VecDeque<Instant>,
    contributions: u64,
    exclusions: u64,
    expirations: u64,
    last: Option<&'static str>,
}

#[derive(Clone, Copy, serde::Serialize)]
pub struct Snapshot {
    pub active_up: bool,
    pub excluded: bool,
    pub failures: usize,
    pub remaining_ms: u64,
    pub contributions: u64,
    pub exclusions: u64,
    pub expirations: u64,
    pub transition: &'static str,
}

impl History {
    fn prune(&mut self, now: Instant) {
        while self.expires.front().is_some_and(|&expiry| expiry <= now) {
            self.expires.pop_front();
        }
    }

    fn add(&mut self, limit: usize, expires: Instant, n: usize) {
        self.contributions = self.contributions.saturating_add(n as u64);
        if self.expires.capacity() < limit {
            self.expires.reserve_exact(limit - self.expires.len());
        }
        // A later completion can acquire the lock first. Only the latest K
        // expirations can affect whether at least K are still live.
        for _ in 0..n.min(limit) {
            if self.expires.len() == limit {
                if self.expires[0] >= expires {
                    return;
                }
                self.expires.pop_front();
            }
            let index = self.expires.partition_point(|&t| t <= expires);
            self.expires.insert(index, expires);
        }
    }
}

impl Policy {
    pub(super) fn prepare(c: &Config) -> Result<Option<Box<Self>>, String> {
        let Some(ms) = c.fail_duration_ms else {
            if c.max_fails.is_some()
                || c.unhealthy_status.is_some()
                || c.unhealthy_latency_ms.is_some()
            {
                return Err(
                    "max_fails, unhealthy_status and unhealthy_latency_ms require fail_duration_ms"
                        .into(),
                );
            }
            return Ok(None);
        };
        if c.passive_health || c.fail_timeout_ms.is_some() {
            return Err(
                "fail_duration_ms requires passive_health = false and no legacy fail_timeout_ms"
                    .into(),
            );
        }
        let limit = c.max_fails.unwrap_or(1);
        if !(1..=1024).contains(&limit) {
            return Err("max_fails: expected 1..=1024".into());
        }
        let mut statuses = Vec::new();
        if let Some(codes) = &c.unhealthy_status {
            if !(1..=16).contains(&codes.len()) {
                return Err("unhealthy_status: supply 1..=16 codes or classes".into());
            }
            for s in codes {
                let code = match s.as_bytes() {
                    [n @ b'2'..=b'5', b'x', b'x'] => u16::from(*n - b'0'),
                    [b'2'..=b'5', b'0'..=b'9', b'0'..=b'9'] => s.parse().unwrap(),
                    _ => return Err("unhealthy_status: use strings 200..599 or 2xx..5xx".into()),
                };
                statuses.push(code);
            }
        }
        Ok(Some(Box::new(Self {
            duration: Duration::from_millis(ms),
            limit,
            statuses,
            latency: c.unhealthy_latency_ms.map(Duration::from_millis),
            windows: (0..c.targets.len()).map(|_| Mutex::default()).collect(),
        })))
    }

    fn contributions(&self, code: u16, elapsed: Duration) -> (usize, bool) {
        (
            self.statuses
                .iter()
                .filter(|&&s| s == code || s == code / 100)
                .count(),
            self.latency.is_some_and(|threshold| elapsed >= threshold),
        )
    }

    // All writers of the active stamp in window mode take this same lock.
    // Expiration is lazy, including on status, queue and probe observations.
    fn current(&self, pool: &Pool, t: &Target) -> (MutexGuard<'_, History>, Instant) {
        let mut h = self.windows[t.index].lock().unwrap();
        let now = Instant::now();
        let was_down = h.expires.len() == self.limit;
        h.prune(now);
        if was_down && h.expires.len() < self.limit {
            h.expirations = h.expirations.saturating_add(1);
            h.last = Some("expired");
            pool.observation()
                .counters
                .passive_expirations_total
                .fetch_add(1, Relaxed);
            if t.retry_at.load(Relaxed) == 0 {
                pool.transition(t, true, "window_expired");
            }
        }
        (h, now)
    }

    pub(super) fn eligible(&self, pool: &Pool, t: &Target) -> bool {
        let (h, _) = self.current(pool, t);
        h.expires.len() < self.limit && t.retry_at.load(Relaxed) == 0
    }

    pub(super) fn checked(&self, pool: &Pool, t: &Target, before: u64, ok: bool) -> bool {
        let (h, _) = self.current(pool, t);
        let next = if ok { 0 } else { ACTIVE_DOWN };
        if (before == 0) == ok
            || t.retry_at
                .compare_exchange(before, next, Relaxed, Relaxed)
                .is_err()
        {
            return false;
        }
        if h.expires.len() < self.limit {
            pool.transition(t, ok, if ok { "probe_success" } else { "probe_failure" });
        }
        true
    }

    pub(super) fn begin(&self) -> Option<Instant> {
        self.latency.map(|_| Instant::now())
    }

    pub(super) fn headers(
        &self,
        pool: &Pool,
        t: &Target,
        code: StatusCode,
        start: Option<Instant>,
    ) {
        if self.statuses.is_empty() && start.is_none() {
            return;
        }
        let at = Instant::now();
        let (status, slow) =
            self.contributions(code.as_u16(), start.map_or(Duration::ZERO, |s| at - s));
        let n = status + usize::from(slow);
        if n == 0 {
            return;
        }
        let counters = &pool.observation().counters;
        counters
            .passive_status_total
            .fetch_add(status as u64, Relaxed);
        counters
            .passive_latency_total
            .fetch_add(u64::from(slow), Relaxed);
        self.record(
            pool,
            t,
            at,
            n,
            match (status, slow) {
                (0, true) => "window_latency",
                (_, false) => "window_status",
                _ => "window_status_latency",
            },
        );
    }

    pub(super) fn transport(&self, pool: &Pool, t: &Target) {
        let now = Instant::now();
        pool.observation()
            .counters
            .passive_transport_total
            .fetch_add(1, Relaxed);
        self.record(pool, t, now, 1, "window_transport");
    }

    fn record(&self, pool: &Pool, t: &Target, at: Instant, n: usize, reason: &'static str) {
        let (mut h, now) = self.current(pool, t);
        let expiry = at + self.duration;
        if expiry <= now {
            h.contributions = h.contributions.saturating_add(n as u64);
            return;
        }
        let was_up = h.expires.len() < self.limit;
        h.add(self.limit, expiry, n);
        if was_up && h.expires.len() == self.limit {
            h.exclusions = h.exclusions.saturating_add(1);
            h.last = Some(reason);
            pool.observation()
                .counters
                .passive_exclusions_total
                .fetch_add(1, Relaxed);
            if t.retry_at.load(Relaxed) == 0 {
                pool.transition(t, false, reason);
            }
        }
    }

    pub(super) fn snapshot(&self, pool: &Pool, t: &Target) -> Snapshot {
        let (h, now) = self.current(pool, t);
        let excluded = h.expires.len() == self.limit;
        Snapshot {
            active_up: t.retry_at.load(Relaxed) == 0,
            excluded,
            failures: h.expires.len(),
            remaining_ms: if excluded {
                (h.expires[0] - now).as_nanos().div_ceil(1_000_000) as u64
            } else {
                0
            },
            contributions: h.contributions,
            exclusions: h.exclusions,
            expirations: h.expirations,
            transition: h.last.unwrap_or("initial"),
        }
    }

    pub(super) fn inherit(&self, old: &Pool, previous: &Target, new: &Target) {
        let (h, _) = old.passive.as_ref().unwrap().current(old, previous);
        let mut fresh = self.windows[new.index].lock().unwrap();
        fresh.expires.clone_from(&h.expires);
        if !fresh.expires.is_empty() {
            fresh.last = Some("inherited");
        }
        if previous.retry_at.load(Relaxed) != 0 {
            new.retry_at.store(ACTIVE_DOWN, Relaxed);
            new.probes.inherited();
        }
    }

    pub(super) fn next_expiry(&self) -> Option<Instant> {
        self.windows
            .iter()
            .filter_map(|w| {
                let history = w.lock().unwrap();
                (history.expires.len() == self.limit).then(|| history.expires[0])
            })
            .min()
    }
}

#[derive(serde::Serialize)]
pub struct Report {
    pub max_fails: usize,
    pub fail_duration_ms: u64,
    pub targets: Vec<Snapshot>,
}

impl Pool {
    pub fn passive_report(&self, probes: Option<&[probe::Snapshot]>) -> Option<Report> {
        let policy = self.passive.as_ref()?;
        // When active checks are enabled, use the observation taken while
        // holding the probe history lock for both health and diagnostics.
        let targets = match probes {
            Some(rows) => rows.iter().map(|r| r.passive.expect("window")).collect(),
            None => self
                .targets
                .iter()
                .map(|t| policy.snapshot(self, t))
                .collect(),
        };
        Some(Report {
            max_fails: policy.limit,
            fail_duration_ms: policy.duration.as_millis() as u64,
            targets,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cfg() -> Config {
        Config {
            passive_health: false,
            fail_duration_ms: Some(2000),
            max_fails: Some(2),
            unhealthy_status: Some(vec!["503".into()]),
            health_path: Some("/ready".into()),
            ..Config::single("http://a".into())
        }
    }

    #[test]
    fn individual_expirations_include_equality_and_survive_completion_reordering() {
        let mut h = History::default();
        let base = Instant::now();
        let instant = |ms| base + Duration::from_millis(ms);
        // The third and fourth failures took the lock before the second.
        for ms in [2000, 2800, 3000, 2300] {
            h.add(2, instant(ms), 1);
        }
        assert_eq!(h.contributions, 4);
        for (now, expected) in [
            (instant(2000), 2),
            (instant(2800) - Duration::from_nanos(1), 2),
            (instant(2800), 1),
            (instant(2800) + Duration::from_nanos(1), 1),
            (instant(3000), 0),
        ] {
            h.prune(now);
            assert_eq!(h.expires.len(), expected);
        }
        // Keeping only the earliest K would recover too soon.
        for k in [1, 2, 3, 16, 1024] {
            let mut all = Vec::new();
            let mut history = History::default();
            for j in 0..4096 {
                let expiry = instant((j * 131) % 1117);
                all.push(expiry);
                history.add(k, expiry, 1);
                assert!(history.expires.len() <= k);
            }
            all.sort_unstable();
            assert!(history.expires.iter().eq(all[all.len() - k..].iter()));
            for tick in 0..=1117 {
                history.prune(instant(tick));
                let n = all.len() - all.partition_point(|&x| x <= instant(tick));
                assert_eq!(history.expires.len(), n.min(k));
            }
        }
    }

    #[test]
    fn status_multiplicity_and_latency_are_independent() {
        let mut config = cfg();
        config.unhealthy_status = Some(["503", "5xx", "503", "429"].map(String::from).into());
        config.unhealthy_latency_ms = Some(50);
        let p = Policy::prepare(&config).unwrap().unwrap();
        let d = Duration::from_millis(50);
        assert_eq!(
            p.contributions(503, d - Duration::from_nanos(1)),
            (3, false)
        );
        assert_eq!(p.contributions(503, d), (3, true));
        assert_eq!(p.contributions(200, d), (0, true));
        assert_eq!(p.contributions(429, Duration::ZERO), (1, false));
        assert_eq!(p.contributions(500, d), (1, true));
        let pool = config.prepare(Path::new(".")).unwrap();
        let t = &pool.targets[0];
        let policy = pool.passive.as_ref().unwrap();
        policy.headers(
            &pool,
            t,
            StatusCode::SERVICE_UNAVAILABLE,
            Some(Instant::now() - d),
        );
        let stats = policy.snapshot(&pool, t);
        assert_eq!(
            (stats.contributions, stats.failures, stats.exclusions),
            (4, 2, 1)
        );
        let counters = &pool.observation().counters;
        assert_eq!(counters.passive_status_total.load(Relaxed), 3);
        assert_eq!(counters.passive_latency_total.load(Relaxed), 1);
        assert_eq!(counters.health_down_total.load(Relaxed), 1);
    }

    #[test]
    fn only_combined_availability_triggers_health_transitions() {
        for passive_first in [true, false] {
            let pool = cfg().prepare(Path::new(".")).unwrap();
            let t = &pool.targets[0];
            let p = pool.passive.as_ref().unwrap();
            let c = &pool.observation().counters;
            let expire = || {
                for deadline in &mut p.windows[0].lock().unwrap().expires {
                    *deadline = Instant::now();
                }
                assert!(!p.snapshot(&pool, t).excluded);
            };
            p.transport(&pool, t);
            if !passive_first {
                t.probe_finished(&pool, 0, Ok(false));
            }
            p.headers(&pool, t, StatusCode::SERVICE_UNAVAILABLE, None);
            if passive_first {
                t.probe_finished(&pool, 0, Ok(false));
            }
            let r = pool.probe_snapshots().next().unwrap().passive.unwrap();
            assert!(!r.active_up && r.excluded);
            assert_eq!(c.health_down_total.load(Relaxed), 1);
            if passive_first {
                expire()
            } else {
                t.probe_finished(&pool, ACTIVE_DOWN, Ok(true));
            }
            assert!(pool.select().is_none());
            assert_eq!(c.health_up_total.load(Relaxed), 0);
            if passive_first {
                t.probe_finished(&pool, ACTIVE_DOWN, Ok(true));
            } else {
                expire()
            }
            assert!(pool.select().is_some());
            assert_eq!(c.health_up_total.load(Relaxed), 1);
            assert_eq!(c.passive_expirations_total.load(Relaxed), 1);
            pool.stop();
            t.probe_finished(&pool, 0, Ok(false));
            assert_eq!(pool.healthy(), 1);
        }
    }

    #[test]
    fn reload_copies_deadlines_not_shared_state() {
        let make = |c: Config| c.prepare(Path::new(".")).unwrap();
        let old = make(cfg());
        let t = &old.targets[0];
        let p = old.passive.as_ref().unwrap();
        p.record(
            &old,
            t,
            Instant::now() - Duration::from_millis(750),
            1,
            "window_transport",
        );
        let new = make(cfg());
        new.inherit_exclusions(&old);
        let next = new.passive.as_ref().unwrap();
        p.transport(&old, t);
        assert_eq!(new.healthy(), 1);
        assert_eq!(old.healthy(), 0);
        next.transport(&new, &new.targets[0]);
        assert_eq!(p.next_expiry(), next.next_expiry());
        let changed = make(Config {
            max_fails: Some(1),
            ..cfg()
        });
        changed.inherit_exclusions(&old);
        assert_eq!(changed.healthy(), 1);
        let r = changed.passive_report(None).unwrap();
        assert_eq!(r.targets[0].failures, 0);
    }

    #[test]
    fn window_validation_and_no_legacy_timeline() {
        for (s, ok) in [
            ("", true),
            ("passive_health=false", true),
            ("fail_duration_ms=1", false),
            ("passive_health=false\nfail_duration_ms=1", true),
            ("passive_health=false\nfail_duration_ms=0", false),
            ("passive_health=false\nfail_duration_ms=3600001", false),
            (
                "passive_health=false\nfail_duration_ms=1\nfail_timeout_ms=5000",
                false,
            ),
            ("max_fails=2", false),
            ("unhealthy_status=['5xx']", false),
            ("unhealthy_latency_ms=2", false),
        ] {
            let c: Config = toml::from_str(&format!("targets=['http://a']\n{s}")).unwrap();
            let got = c.prepare(Path::new("."));
            assert_eq!(got.is_ok(), ok, "{s}");
            if let Ok(p) = got {
                assert_eq!(p.passive.is_some(), s.contains("fail_duration"));
            }
        }
        for (s, ok) in [
            ("max_fails=1024", true),
            ("max_fails=1025", false),
            ("max_fails=0", false),
            ("unhealthy_latency_ms=1", true),
            ("unhealthy_latency_ms=0", false),
            ("unhealthy_latency_ms=3600001", false),
            ("unhealthy_status=[]", false),
            ("unhealthy_status=['5XX']", false),
            ("unhealthy_status=['101']", false),
            ("unhealthy_status=['2xx','200','599']", true),
            ("unhealthy_status=['600']", false),
            ("unhealthy_status=[' 503']", false),
        ] {
            let c: Config = toml::from_str(&format!(
                "targets=['http://a']\npassive_health=false\nfail_duration_ms=3600000\n{s}"
            ))
            .unwrap();
            assert_eq!(c.prepare(Path::new(".")).is_ok(), ok, "{s}");
        }
    }

    #[tokio::test]
    async fn queue_rechecks_deadlines_without_a_release_or_probe() {
        let pool = Config {
            targets: vec!["http://a".into(), "http://b".into()],
            max_queue: 1,
            max_in_flight: 1,
            queue_timeout_ms: 1000,
            fail_duration_ms: Some(25),
            max_fails: Some(1),
            ..cfg()
        }
        .prepare(Path::new("."))
        .unwrap();
        let t = &pool.targets[0];
        let p = pool.passive.as_ref().unwrap();
        p.transport(&pool, t);
        let _lease = pool.lease(&pool.targets[1]).unwrap();
        assert_eq!(pool.acquire().await.unwrap().0.index, 0);
        assert_eq!(pool.waiting(), 0);
        assert_eq!(pool.healthy(), 2);
    }
}
