//! Publication is scoped to the current service. Automatic managers never write
//! the manual bundle. Secret material is deliberately absent from Report.
use super::risk::{Assessment, Clock, Facts, Policy};
use super::{Entry, Leaf, Material, Service, now};
use serde::Serialize;
use std::{
    fmt::Write,
    fs::OpenOptions,
    io::Read,
    os::{fd::AsRawFd, unix::fs::OpenOptionsExt},
    path::{Path, PathBuf},
    sync::{
        Arc,
        atomic::{AtomicU64, Ordering::Relaxed},
    },
};

pub(super) struct Files {
    site: usize,
    host: String,
    cert: PathBuf,
    key: PathBuf,
    static_roots: Arc<[PathBuf]>,
}

impl Files {
    pub(super) fn new(
        site: usize,
        host: String,
        cert: PathBuf,
        key: PathBuf,
        static_roots: Arc<[PathBuf]>,
    ) -> Self {
        Self {
            site,
            host,
            cert,
            key,
            static_roots,
        }
    }
    pub(super) fn read(&self) -> Result<Leaf, &'static str> {
        let cert = read_pem(&self.cert, &[], "read_cert")?;
        let key = read_pem(&self.key, &self.static_roots, "read_key")?;
        let leaf = Leaf::parse(&self.host, &cert, &key)?;
        if !leaf.valid() {
            return Err("invalid_validity");
        }
        Ok(leaf)
    }
}

fn read_pem(
    path: &Path,
    static_roots: &[PathBuf],
    error: &'static str,
) -> Result<Vec<u8>, &'static str> {
    // Refuse devices/FIFOs even if a previously valid file was replaced.
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(rustix::fs::OFlags::NONBLOCK.bits() as i32)
        .open(path)
        .map_err(|_| error)?;
    if !file.metadata().map_err(|_| error)?.is_file() {
        return Err(error);
    }
    // A symlink may have changed since activation. Check the open file on
    // Linux, without resolving a path a second time before reading the key.
    if !static_roots.is_empty() {
        let target =
            std::fs::read_link(format!("/proc/self/fd/{}", file.as_raw_fd())).map_err(|_| error)?;
        if !target.is_absolute() || static_roots.iter().any(|root| target.starts_with(root)) {
            return Err("key_in_static_root");
        }
    }
    let mut value = Vec::new();
    file.take(4 * 1024 * 1024 + 1)
        .read_to_end(&mut value)
        .map_err(|_| error)?;
    (value.len() <= 4 * 1024 * 1024)
        .then_some(value)
        .ok_or(error)
}

#[derive(Clone, Default, Serialize)]
pub(super) struct Progress {
    version: u64,
    attempts: u64,
    successes: u64,
    failures: u64,
    last_success: Option<i64>,
    last_failure: Option<i64>,
    failure_stage: Option<&'static str>,
    failure_reason: Option<&'static str>,
    consecutive_failures: u64,
    retry_at: Option<i64>,
    #[serde(skip)]
    working: bool,
    #[serde(skip)]
    missed: bool,
}

impl Material {
    pub(super) fn new(leaf: Option<Leaf>) -> Self {
        let progress = Progress {
            version: u64::from(leaf.is_some()),
            last_success: leaf.as_ref().filter(|l| l.valid()).map(|_| now()),
            ..Progress::default()
        };
        Self {
            subscription: None,
            born: std::time::Instant::now(),
            leaf,
            progress,
            proof: None,
        }
    }
    pub(super) fn facts(&self, source: &'static str) -> Facts {
        Facts {
            source,
            validity: self.leaf.as_ref().map(|l| (l.start, l.end)),
            renewal: self.leaf.as_ref().map(Leaf::renewal),
            retry: self.progress.retry_at,
            failures: self.progress.consecutive_failures,
            missed: self.progress.missed,
            born: self.born,
            version: self.progress.version,
            stage: self.progress.failure_stage,
        }
    }
    fn changed(&self, phase: &str) {
        if let Some(subscription) = &self.subscription {
            subscription.changed(self, phase);
        }
    }
    pub(super) fn begin(&mut self) {
        let p = &mut self.progress;
        p.working = true;
        p.attempts += 1;
        p.retry_at = None;
        self.changed("begin");
    }
    pub(super) fn failure(&mut self, stage: &'static str, reason: &'static str, wait: Option<i64>) {
        let p = &mut self.progress;
        let at = now();
        p.failures += 1;
        p.working = false;
        p.last_failure = Some(at);
        p.failure_stage = Some(stage);
        p.failure_reason = Some(reason);
        p.consecutive_failures = p.consecutive_failures.saturating_add(1);
        p.retry_at = wait.map(|delay| at.saturating_add(delay));
        p.missed |= p
            .retry_at
            .zip(self.leaf.as_ref())
            .is_some_and(|(t, l)| t >= l.end);
        self.changed("failure");
    }
    pub(super) fn publish(&mut self, leaf: Leaf) -> bool {
        let updated = self
            .leaf
            .as_ref()
            .is_none_or(|l| l.key.cert != leaf.key.cert);
        let p = &mut self.progress;
        if updated {
            p.version += 1;
            self.leaf = Some(leaf);
        }
        p.successes += 1;
        p.last_success = Some(now());
        p.retry_at = None;
        p.working = false;
        p.consecutive_failures = 0;
        p.missed = false;
        self.changed("publish");
        updated
    }
}

pub struct Candidate(Vec<Result<Leaf, &'static str>>);

impl Service {
    pub async fn prepare_manual(self: &Arc<Self>) -> Result<Candidate, String> {
        let service = self.clone();
        tokio::task::spawn_blocking(move || {
            Candidate(service.manual.iter().map(Files::read).collect())
        })
        .await
        .map_err(|_| "certificate reader failed".into())
    }

    /// Caller holds the same writer guard used for full reload and checks drain.
    pub fn publish_manual(&self, candidate: Candidate) -> Result<usize, String> {
        let mut results = candidate.0;
        for r in &mut results {
            if r.as_ref().is_ok_and(|l| !l.valid()) {
                *r = Err("invalid_validity")
            }
        }
        let mut next = (**self.resolver.bundle.load()).clone();
        let mut error = String::new();
        for (i, result) in results.iter().enumerate() {
            if let Err(code) = result {
                next[i].begin();
                next[i].failure("manual", code, None);
                let _ = writeln!(error, "site[{}].tls: {code}", self.manual[i].site);
            }
        }
        if !error.is_empty() {
            // Only diagnostics change. All certified keys remain from one epoch.
            self.resolver.bundle.store(Arc::new(next));
            return Err(error);
        }
        let mut changed = 0;
        for (state, leaf) in next.iter_mut().zip(results) {
            state.begin();
            changed += usize::from(state.publish(leaf.expect("validated manual candidate")));
        }
        self.resolver.bundle.store(Arc::new(next));
        Ok(changed)
    }
}

#[derive(Serialize)]
pub struct Report<'a> {
    #[serde(flatten)]
    assessment: Assessment,
    site: usize,
    host: &'a str,
    source: &'static str,
    available: bool,
    state: &'static str,
    not_before: Option<i64>,
    not_after: Option<i64>,
    remaining_seconds: Option<i64>,
    fingerprint_sha256: Option<String>,
    renew_at: Option<i64>,
    #[serde(flatten)]
    progress: Progress,
}

fn report<'a>(
    site: usize,
    host: &'a str,
    source: &'static str,
    material: &Material,
    clock: Clock,
    policy: Policy,
) -> Report<'a> {
    let at = clock.utc;
    let progress = material.progress.clone();
    let leaf = material.leaf.as_ref();
    let state = if matches!(source, "manual" | "off") {
        "unmanaged"
    } else if progress.working {
        if leaf.is_some() {
            "renewing"
        } else {
            "issuing"
        }
    } else if progress.retry_at.is_some() {
        "retry"
    } else if leaf.is_none_or(|l| l.renewal() <= at) {
        "pending"
    } else {
        "scheduled"
    };
    Report {
        assessment: material.facts(source).assess(clock, policy),
        site,
        host,
        source,
        state,
        progress,
        available: leaf.is_some_and(|l| (l.start..l.end).contains(&at)),
        not_before: leaf.map(|l| l.start),
        not_after: leaf.map(|l| l.end),
        remaining_seconds: leaf.map(|l| (l.end - at).max(0)),
        fingerprint_sha256: leaf.map(|l| l.fingerprint.clone()),
        renew_at: leaf.filter(|_| state == "scheduled").map(Leaf::renewal),
    }
}

pub fn inventory<'a>(
    service: Option<&Service>,
    names: &'a [String],
    policy: Policy,
) -> Vec<Report<'a>> {
    let bundle = service.map(|s| s.resolver.bundle.load());
    let at = Clock::read();
    names
        .iter()
        .enumerate()
        .map(
            |(i, host)| match service.and_then(|s| s.resolver.names.get(host)) {
                Some(Entry::Managed(source, m)) => {
                    report(i, host, source, &m.read().unwrap(), at, policy)
                }
                Some(Entry::Manual(idx)) => report(
                    i,
                    host,
                    "manual",
                    &bundle.as_ref().unwrap()[*idx],
                    at,
                    policy,
                ),
                _ => report(i, host, "off", &Material::new(None), at, policy),
            },
        )
        .collect()
}

pub fn earliest(rows: &[Report<'_>]) -> u64 {
    rows.iter()
        .filter(|r| r.source != "off")
        .map(|r| r.not_after.unwrap_or(0).max(0) as u64)
        .min()
        .unwrap_or(0)
}

static ISSUE_OK: AtomicU64 = AtomicU64::new(0);
static ISSUE_ERROR: AtomicU64 = AtomicU64::new(0);
static RENEW_OK: AtomicU64 = AtomicU64::new(0);
static RENEW_ERROR: AtomicU64 = AtomicU64::new(0);

pub(super) fn acme_result(renewal: bool, ok: bool) {
    match (renewal, ok) {
        (false, true) => &ISSUE_OK,
        (false, false) => &ISSUE_ERROR,
        (true, true) => &RENEW_OK,
        (true, false) => &RENEW_ERROR,
    }
    .fetch_add(1, Relaxed);
}

pub fn metrics(out: &mut String, rows: &[Report<'_>]) {
    for (name, count) in [
        ("issue_success", &ISSUE_OK),
        ("issue_failure", &ISSUE_ERROR),
        ("renew_success", &RENEW_OK),
        ("renew_failure", &RENEW_ERROR),
    ] {
        let _ = writeln!(
            out,
            "# TYPE kubio_acme_{name}_total counter\nkubio_acme_{name}_total {}",
            count.load(Relaxed)
        );
    }
    for name in ["available", "expired", "pending", "retry", "working"] {
        let _ = writeln!(out, "# TYPE kubio_certificate_{name} gauge");
        for r in rows {
            let value = match name {
                "available" => r.available,
                "expired" => r.remaining_seconds == Some(0),
                "pending" => r.source == "acme" && r.not_after.is_none(),
                "retry" => r.state == "retry",
                _ => r.progress.working,
            };
            let _ = writeln!(
                out,
                "kubio_certificate_{name}{{site=\"{}\"}} {}",
                r.site,
                u8::from(value)
            );
        }
    }

    for field in [
        "risk",
        "not_after_seconds",
        "retry_at_seconds",
        "retry_margin_seconds",
    ] {
        let _ = writeln!(out, "# TYPE kubio_certificate_{field} gauge");
        for r in rows.iter().filter(|r| r.source != "off") {
            let value = match field {
                "risk" => Some(r.assessment.risk as i64),
                "not_after_seconds" => r.not_after,
                "retry_at_seconds" => r.progress.retry_at,
                _ => r.assessment.retry_margin_seconds,
            };
            if let Some(value) = value {
                let _ = writeln!(
                    out,
                    "kubio_certificate_{field}{{site=\"{}\",source=\"{}\"}} {value}",
                    r.site, r.source
                );
            }
        }
    }
}

pub fn assignments(out: &mut String, rows: &[Report<'_>], ids: &[u64]) {
    out.push_str("# TYPE kubio_certificate_identity gauge\n");
    for (r, id) in rows.iter().zip(ids).filter(|(r, _)| r.source != "off") {
        let _ = writeln!(
            out,
            "kubio_certificate_identity{{site=\"{}\",source=\"{}\"}} {id}",
            r.site, r.source
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make() -> Leaf {
        let leaf = rcgen::generate_simple_self_signed(vec!["service.test".into()]).unwrap();
        Leaf::parse(
            "service.test",
            leaf.cert.pem().as_bytes(),
            leaf.signing_key.serialize_pem().as_bytes(),
        )
        .unwrap()
    }

    #[test]
    fn first_issue_retry_expiry_and_replacement_are_distinct() {
        let mut m = Material::new(None);
        let at = now();
        let snap = |m: &Material, t| {
            report(
                0,
                "service.test",
                "acme",
                m,
                Clock {
                    utc: t,
                    ms: t * 1000,
                    tick: std::time::Instant::now(),
                },
                Policy::default(),
            )
        };
        assert_eq!(snap(&m, at).state, "pending");
        m.begin();
        assert_eq!(snap(&m, at).state, "issuing");
        let mut first = make();
        first.end = at + 30;
        first.start = at - 15;
        m.publish(first.clone());
        assert_eq!(snap(&m, at).renew_at, Some(at + 15));
        assert_eq!(snap(&m, at + 15).state, "pending");
        m.begin();
        assert_eq!(snap(&m, at + 16).state, "renewing");
        m.failure("storage", "state_io", Some(5));
        let retry = snap(&m, at + 29);
        assert!(retry.available && retry.state == "retry");
        let expired = snap(&m, at + 30);
        assert!(!expired.available && expired.remaining_seconds == Some(0));
        assert_eq!(expired.progress.version, 1);
        m.begin();
        m.publish(make());
        assert_eq!(m.progress.version, 2);
        assert_eq!(m.progress.consecutive_failures, 0);
        assert_eq!(m.progress.attempts, 3);
        assert_eq!(m.progress.failures, 1);
        assert!(m.progress.last_failure.is_some() && m.progress.retry_at.is_none());
        assert_ne!(m.leaf.as_ref().unwrap().fingerprint, first.fingerprint);
    }

    #[test]
    fn off_does_not_mask_earliest_but_missing_acme_does() {
        let m = Material::new(Some(make()));
        let off = Material::new(None);
        let mut rows = vec![
            report(0, "off", "off", &off, Clock::read(), Policy::default()),
            report(1, "on", "manual", &m, Clock::read(), Policy::default()),
        ];
        assert_eq!(earliest(&rows), m.leaf.as_ref().unwrap().end as u64);
        assert!(
            rows.iter()
                .all(|r| r.renew_at.is_none() && r.state == "unmanaged")
        );
        rows.push(report(
            2,
            "other",
            "acme",
            &off,
            Clock::read(),
            Policy::default(),
        ));
        assert_eq!(earliest(&rows), 0);
        let mut out = String::new();
        metrics(&mut out, &rows);
        assert!(!out.contains("other") && !out.contains(&m.leaf.unwrap().fingerprint));
    }
}
