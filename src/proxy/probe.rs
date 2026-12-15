//! Prepared once per pool. Only the serial probe and management readers take
//! the history lock. Passive failures invalidate progress via the existing stamp.
use super::*;
use std::sync::Mutex;

pub(super) struct Policy {
    path: PathAndQuery,
    method: Method,
    status: u16,
    headers: HeaderMap,
    pub passes: u16,
    pub fails: u16,
}

const HEADER_NAMES: &[&str] = &[
    "x-probe",
    "x-health-check",
    "x-health-probe",
    "x-health",
    "x-region",
    "x-environment",
    "x-probe-id",
    "user-agent",
];

impl Policy {
    pub fn prepare(cfg: &Config) -> Result<Option<Arc<Self>>, String> {
        let Some(path) = &cfg.health_path else {
            for (present, name) in [
                (cfg.health_timeout_ms.is_some(), "health_timeout_ms"),
                (cfg.health_passes.is_some(), "health_passes"),
                (cfg.health_fails.is_some(), "health_fails"),
                (cfg.health_method.is_some(), "health_method"),
                (cfg.health_status.is_some(), "health_status"),
                (cfg.health_headers.is_some(), "health_headers"),
            ] {
                if present {
                    return Err(format!("{name}: requires health_path, e.g. /healthz"));
                }
            }
            return Ok(None);
        };
        let path = path
            .parse::<PathAndQuery>()
            .ok()
            .filter(|u| path.starts_with('/') && u.as_str() == path)
            .ok_or("health_path: expected an absolute path, e.g. /healthz")?;
        let count = |threshold: Option<u16>, name: &str| match threshold {
            Some(0) => Err(format!("{name}: expected 1..=65535, e.g. 2")),
            value => Ok(value.unwrap_or(1)),
        };
        let method = match cfg.health_method.as_deref().unwrap_or("GET") {
            "GET" => Method::GET,
            "HEAD" => Method::HEAD,
            _ => return Err("health_method: expected GET or HEAD".into()),
        };
        let status = match cfg.health_status.as_deref().unwrap_or("2xx").as_bytes() {
            [n @ b'2'..=b'5', b'x', b'x'] => u16::from(n - b'0'),
            [n @ b'2'..=b'5', m @ b'0'..=b'9', k @ b'0'..=b'9'] => {
                u16::from(n - b'0') * 100 + u16::from(m - b'0') * 10 + u16::from(k - b'0')
            }
            _ => return Err(r#"health_status: expected "200".."599" or "2xx".."5xx""#.into()),
        };
        let mut headers = HeaderMap::new();
        if let Some(fields) = &cfg.health_headers {
            if fields.is_empty() || fields.len() > HEADER_NAMES.len() {
                return Err("health_headers: expected a nonempty table of allowed fields".into());
            }
            for (name, value) in fields {
                let name = HeaderName::from_bytes(name.as_bytes())
                    .ok()
                    .filter(|key| {
                        HEADER_NAMES.contains(&key.as_str()) && !headers.contains_key(key)
                    })
                    .ok_or("health_headers: expected unique allowed names, e.g. X-Probe")?;
                if value.is_empty()
                    || value.len() > 256
                    || value.trim() != value
                    || value
                        .bytes()
                        .any(|b| !(32..=126).contains(&b) || b",${}".contains(&b))
                {
                    return Err(
                        "health_headers: expected a single static ASCII value of 1..=256 bytes"
                            .into(),
                    );
                }
                let mut value =
                    HeaderValue::from_str(value).map_err(|_| "health_headers: invalid value")?;
                value.set_sensitive(true);
                headers.insert(name, value);
            }
        }
        Ok(Some(Arc::new(Self {
            path,
            method,
            status,
            headers,
            passes: count(cfg.health_passes, "health_passes")?,
            fails: count(cfg.health_fails, "health_fails")?,
        })))
    }

    pub fn request(&self) -> Request<Body> {
        let mut req = Request::new(empty());
        *req.uri_mut() = Uri::builder()
            .path_and_query(self.path.clone())
            .build()
            .unwrap();
        *req.method_mut() = self.method.clone();
        *req.headers_mut() = self.headers.clone();
        req
    }

    pub fn matches(&self, status: StatusCode) -> bool {
        let code = status.as_u16();
        code == self.status || code / 100 == self.status
    }
}

#[derive(Default)]
struct History {
    successes: u64,
    failures: u64,
    // A run toward the next transition belongs to one retry_at stamp.
    stamp: u64,
    progress: u16,
    last: Option<&'static str>,
}

#[derive(Default)]
pub(super) struct Tracker(Mutex<History>);

impl Tracker {
    pub fn inherited(&self) {
        self.0.lock().unwrap().last = Some("inherited");
    }
}

pub struct Snapshot {
    pub healthy: bool,
    pub successes: u64,
    pub failures: u64,
    pub progress: u16,
    pub transition: &'static str,
}

impl Target {
    pub(super) fn probe_finished(&self, pool: &Pool, before: u64, outcome: Result<bool, Failure>) {
        let policy = pool.health.as_ref().expect("active probe policy");
        let mut h = self.probes.0.lock().unwrap();
        if pool.stop.is_cancelled() {
            return;
        }
        let ok = outcome == Ok(true);
        if ok {
            h.failures = 0;
            h.successes = h.successes.saturating_add(1);
        } else {
            let counters = &pool.observation().counters;
            h.successes = 0;
            h.failures = h.failures.saturating_add(1);
            counters.probe_failures_total.fetch_add(1, Relaxed);
            if pool.config.health_timeout_ms.is_some() && outcome == Err(Failure::HeaderTimeout) {
                counters.probe_timeouts_total.fetch_add(1, Relaxed);
            }
        }
        if before != h.stamp {
            h.progress = 0;
            h.stamp = before;
        }
        // A stale result is still an observed completion but cannot be used
        // for recovery, including the first pass of a later run.
        if (before == 0) == ok || self.retry_at.load(Relaxed) != before {
            h.progress = 0;
            return;
        }
        h.progress = h.progress.saturating_add(1);
        if h.progress < if ok { policy.passes } else { policy.fails } {
            return;
        }
        h.progress = 0;
        if self.checked(pool, before, ok) {
            h.last = Some(if ok { "probe_success" } else { "probe_failure" });
        }
    }

    fn snapshot(&self) -> Snapshot {
        let h = self.probes.0.lock().unwrap();
        let stamp = self.retry_at.load(Relaxed);
        let transition = match (stamp == 0, h.last) {
            (true, _) => h.last.unwrap_or("initial"),
            (false, Some(reason @ ("probe_failure" | "inherited"))) => reason,
            _ => "passive_failure",
        };
        Snapshot {
            healthy: stamp == 0,
            successes: h.successes,
            failures: h.failures,
            progress: if stamp == h.stamp { h.progress } else { 0 },
            transition,
        }
    }
}

impl Pool {
    pub fn probe_snapshots(&self) -> impl Iterator<Item = Snapshot> + '_ {
        self.targets.iter().map(|t| t.snapshot())
    }

    pub fn probe_limits(&self) -> Option<(u16, u16)> {
        self.health.as_ref().map(|p| (p.passes, p.fails))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn config(passes: u16, fails: u16) -> Config {
        Config {
            health_path: Some("/health".into()),
            health_passes: Some(passes),
            health_fails: Some(fails),
            health_timeout_ms: Some(500),
            ..Config::single("http://a".into())
        }
    }

    fn result(t: &Target, p: &Pool, ok: bool) {
        t.probe_finished(p, t.retry_at.load(Relaxed), Ok(ok));
    }

    #[test]
    fn short_sequences_agree_with_suffix_model() {
        for passes in 1..=4 {
            for fails in 1..=4 {
                let pool = config(passes, fails).prepare(Path::new(".")).unwrap();
                let up = "S".repeat(passes.into());
                let down = "F".repeat(fails.into());
                for bits in 0..256 {
                    let t = Target::parse("http://a", 1).unwrap();
                    let mut seq = String::new();
                    let mut expected = true;
                    for bit in 0..8 {
                        let ok = bits & (1 << bit) != 0;
                        seq.push(if ok { 'S' } else { 'F' });
                        result(&t, &pool, ok);
                        if seq.ends_with(&down) {
                            expected = false;
                        }
                        if seq.ends_with(&up) {
                            expected = true;
                        }
                        assert_eq!(t.healthy(&pool), expected, "{passes}/{fails}: {seq}");
                    }
                }
            }
        }
    }

    #[test]
    fn maximum_threshold_and_long_streaks_do_not_wrap() {
        let pool = config(u16::MAX, u16::MAX).prepare(Path::new(".")).unwrap();
        let t = &pool.targets[0];
        for ok in [false, true] {
            for _ in 1..u16::MAX {
                result(t, &pool, ok);
                assert_ne!(t.healthy(&pool), ok);
            }
            result(t, &pool, ok);
            result(t, &pool, ok);
            let row = t.snapshot();
            assert_eq!(t.healthy(&pool), ok);
            assert_eq!(row.progress, 0);
            assert_eq!(row.successes + row.failures, 65536);
        }
    }

    #[test]
    fn later_passive_failure_invalidates_both_pending_and_earned_passes() {
        let pool = config(2, 3).prepare(Path::new(".")).unwrap();
        let t = &pool.targets[0];
        for failure in [Failure::Refused, Failure::Transport, Failure::HeaderTimeout] {
            t.probe_finished(&pool, 0, Err(failure));
        }
        assert!(!t.healthy(&pool));
        result(t, &pool, true);
        assert_eq!(t.snapshot().progress, 1);
        let before = t.retry_at.load(Relaxed);
        t.failed(&pool, "upstream_5xx");
        assert_eq!(t.snapshot().progress, 0);
        t.probe_finished(&pool, before, Ok(true));
        assert_eq!(t.snapshot().progress, 0);
        result(t, &pool, true);
        assert!(!t.healthy(&pool));
        result(t, &pool, true);
        assert!(t.healthy(&pool));
        t.failed(&pool, "upstream_transport");
        t.probe_finished(&pool, 0, Ok(true));
        assert_eq!(t.snapshot().transition, "passive_failure");
        assert_eq!(t.snapshot().progress, 0);
        pool.stop();
        result(t, &pool, true);
        assert_eq!(t.snapshot().progress, 0);
        assert_eq!(t.snapshot().successes, 5);
    }

    #[test]
    fn request_policy_bounds_and_static_headers() {
        for k in HEADER_NAMES {
            let mut c = config(1, 1);
            c.health_headers = Some([(k.to_string(), "a".repeat(256))].into());
            c.health_method = Some("HEAD".into());
            let p = Policy::prepare(&c).unwrap().unwrap();
            let req = p.request();
            assert_eq!(req.method(), Method::HEAD);
            assert!(req.body().is_end_stream());
            assert!(req.headers()[*k].is_sensitive());
        }
        for code in ["200", "204", "2xx", "3xx", "4xx", "5xx", "599"] {
            let mut c = config(1, 1);
            c.health_status = Some(code.into());
            let p = Policy::prepare(&c).unwrap().unwrap();
            for n in 100..=599 {
                let s = StatusCode::from_u16(n).unwrap();
                assert_eq!(
                    p.matches(s),
                    s.as_str() == code || format!("{}xx", n / 100) == code
                );
            }
        }
    }
}
