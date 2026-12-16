//! Process-wide, bounded origin telemetry. Only health transitions touch the
//! log rate limiter. Request accounting has neither locks nor metric labels.
use std::{
    fmt,
    sync::{
        Arc, Mutex,
        atomic::{AtomicU64, Ordering::Relaxed},
    },
    time::{Duration, Instant},
};

#[derive(Clone, Copy, Default)]
pub struct Trace {
    pub pool: Option<usize>,
    pub target: Option<usize>,
    pub retries: usize,
    pub failure: Option<&'static str>,
}

impl Trace {
    pub(super) fn update(f: impl FnOnce(&mut Self)) {
        let _ = crate::server::TRACE.try_with(|cell| {
            let mut trace = cell.get();
            f(&mut trace);
            cell.set(trace);
        });
    }
}

#[derive(Debug)]
pub struct BodyFailure {
    pub reason: &'static str,
}

impl fmt::Display for BodyFailure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.reason)
    }
}

impl std::error::Error for BodyFailure {}

macro_rules! metrics {
    ($($name:ident),* $(,)?) => {
        #[derive(Default)]
        pub struct Counters {
            $(pub(super) $name: AtomicU64,)*
            log_window: Mutex<Option<(Instant, u32)>>,
        }

        impl Counters {
            pub fn fields(&self) -> Vec<(&'static str, u64)> {
                let mut fields = vec![$((stringify!($name), self.$name.load(Relaxed)),)*];
                let closed = self.upstream_closed_total.load(Relaxed);
                fields.push(("upstream_open_connections",
                             self.upstream_opened_total.load(Relaxed).saturating_sub(closed)));
                fields
            }
        }
    };
}

metrics! {
    attempts_total, retries_total, probes_total, probe_failures_total, probe_timeouts_total, active_probes,
    health_down_total, health_up_total, health_inherited_total, health_log_suppressed_total,
    upstream_queued_total, upstream_no_healthy_total, upstream_limit_total,
    upstream_queue_timeout_total, upstream_retry_budget_total,
    upstream_connect_refused_total, upstream_connect_total, upstream_header_timeout_total,
    upstream_transport_total, upstream_upload_total, upstream_upload_timeout_total,
    upstream_5xx_total, upstream_body_error_total, upstream_body_timeout_total,
    upstream_invalid_upgrade_total, upstream_opened_total, upstream_closed_total,
    upstream_reused_total, upstream_first_headers_total, upstream_no_headers_total,
    upstream_dial_skipped_total,
    passive_transport_total, passive_status_total, passive_latency_total,
    passive_exclusions_total, passive_expirations_total,
}

pub(super) struct Observer {
    pub(super) generation: u64,
    pub(super) pool: usize,
    pub(super) counters: Arc<Counters>,
}

impl Observer {
    pub(super) fn transition(&self, target: &super::Target, healthy: bool, reason: &'static str) {
        let c = &self.counters;
        if healthy {
            &c.health_up_total
        } else {
            &c.health_down_total
        }
        .fetch_add(1, Relaxed);
        // Keep the first failure and its recovery even if they occur in
        // the same second. A process-wide cap also covers rapid reloads.
        let now = target.elapsed_ms();
        if target.next_log[usize::from(healthy)]
            .try_update(Relaxed, Relaxed, |next| (now >= next).then_some(now + 1000))
            .is_err()
            || !c.log_allowed()
            || !crate::server::health_log(self.generation, self.pool, target.index, healthy, reason)
        {
            c.health_log_suppressed_total.fetch_add(1, Relaxed);
        }
    }
}

impl Counters {
    fn log_allowed(&self) -> bool {
        let mut window = self.log_window.lock().unwrap_or_else(|e| e.into_inner());
        let (start, count) = window.get_or_insert_with(|| (Instant::now(), 0));
        if start.elapsed() >= Duration::from_secs(1) {
            *start = Instant::now();
            *count = 0;
        }
        if *count == 32 {
            return false;
        }
        *count += 1;
        true
    }
}

pub(super) struct Probe<'a>(&'a Counters);

impl<'a> Probe<'a> {
    pub(super) fn start(c: &'a Counters) -> Self {
        c.probes_total.fetch_add(1, Relaxed);
        c.active_probes.fetch_add(1, Relaxed);
        Self(c)
    }
}

impl Drop for Probe<'_> {
    fn drop(&mut self) {
        self.0.active_probes.fetch_sub(1, Relaxed);
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum Failure {
    NoHealthy,
    Limit,
    QueueTimeout,
    Budget,
    Refused,
    Connect,
    HeaderTimeout,
    Transport,
    Upload,
    UploadTimeout,
    InvalidUpgrade,
    ServerError,
}

impl Failure {
    pub(super) fn status(self) -> u16 {
        match self {
            Self::NoHealthy | Self::Limit | Self::QueueTimeout => 503,
            Self::Budget | Self::HeaderTimeout | Self::UploadTimeout => 504,
            Self::Upload => 400,
            Self::Refused
            | Self::Connect
            | Self::Transport
            | Self::InvalidUpgrade
            | Self::ServerError => 502,
        }
    }

    pub(super) fn retryable(self) -> bool {
        matches!(
            self,
            Self::Refused | Self::Connect | Self::Transport | Self::HeaderTimeout
        )
    }

    pub(super) fn record(self, c: &Counters) -> &'static str {
        let (reason, count) = match self {
            Self::NoHealthy => ("upstream_no_healthy", &c.upstream_no_healthy_total),
            Self::Limit => ("upstream_limit", &c.upstream_limit_total),
            Self::QueueTimeout => ("upstream_queue_timeout", &c.upstream_queue_timeout_total),
            Self::Budget => ("upstream_retry_budget", &c.upstream_retry_budget_total),
            Self::Refused => (
                "upstream_connect_refused",
                &c.upstream_connect_refused_total,
            ),
            Self::Connect => ("upstream_connect", &c.upstream_connect_total),
            Self::HeaderTimeout => ("upstream_header_timeout", &c.upstream_header_timeout_total),
            Self::Transport => ("upstream_transport", &c.upstream_transport_total),
            Self::Upload => ("upstream_upload", &c.upstream_upload_total),
            Self::UploadTimeout => ("upstream_upload_timeout", &c.upstream_upload_timeout_total),
            Self::InvalidUpgrade => (
                "upstream_invalid_upgrade",
                &c.upstream_invalid_upgrade_total,
            ),
            Self::ServerError => ("upstream_5xx", &c.upstream_5xx_total),
        };
        count.fetch_add(1, Relaxed);
        Trace::update(|trace| trace.failure = Some(reason));
        reason
    }
}
