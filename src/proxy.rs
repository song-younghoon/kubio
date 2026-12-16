//! Immutable upstream configuration. No network activity until start() or send().
mod observe;
mod passive;
mod probe;
mod transport;
mod wire;

use std::{
    fmt::Write,
    net::SocketAddr,
    path::{Path, PathBuf},
    sync::{
        Arc, OnceLock,
        atomic::{AtomicU64, AtomicUsize, Ordering::Relaxed},
    },
    time::Duration,
};

use http::{
    HeaderMap, HeaderName, HeaderValue, Method, Request, Response, StatusCode, Uri, Version,
    header::{CONNECTION, HOST, TE, UPGRADE},
    uri::PathAndQuery,
};
use http_body_util::{BodyExt, Empty};
use hyper::body::Body as _;
pub use observe::{BodyFailure, Counters, Trace};
use observe::{Failure, Observer, Probe};
use serde::Deserialize;
use tokio::{
    sync::{Notify, Semaphore},
    time::{Instant, sleep, timeout, timeout_at},
};
use tokio_util::sync::CancellationToken;
use transport::{Clients, StreamingBody};

use crate::{Body, reply};

#[derive(Default, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Balance {
    #[default]
    RoundRobin,
    LeastConn,
    Random,
    First,
}

#[derive(Deserialize, PartialEq)]
#[serde(deny_unknown_fields, default)]
pub struct Config {
    targets: Vec<String>,
    balance: Balance,
    random_ties: bool,
    passive_health: bool,
    health_path: Option<String>,
    health_interval_ms: u64,
    health_timeout_ms: Option<u64>,
    health_passes: Option<u16>,
    health_fails: Option<u16>,
    health_counting: Option<String>,
    health_method: Option<String>,
    health_status: Option<String>,
    health_headers: Option<std::collections::BTreeMap<String, String>>,
    fail_timeout_ms: Option<u64>,
    fail_duration_ms: Option<u64>,
    max_fails: Option<usize>,
    unhealthy_status: Option<Vec<String>>,
    unhealthy_latency_ms: Option<u64>,
    connect_timeout_ms: u64,
    header_timeout_ms: u64,
    idle_timeout_ms: u64,
    max_in_flight: usize,
    max_idle: usize,
    max_queue: usize,
    queue_timeout_ms: u64,
    retries: usize,
    retry_budget_ms: u64,
    ca_file: Option<PathBuf>,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            targets: vec![],
            balance: Balance::RoundRobin,
            random_ties: false,
            passive_health: true,
            health_path: None,
            health_interval_ms: 5_000,
            health_timeout_ms: None,
            health_passes: None,
            health_fails: None,
            health_counting: None,
            health_method: None,
            health_status: None,
            health_headers: None,
            fail_timeout_ms: None,
            fail_duration_ms: None,
            max_fails: None,
            unhealthy_status: None,
            unhealthy_latency_ms: None,
            connect_timeout_ms: 3_000,
            header_timeout_ms: 30_000,
            idle_timeout_ms: 60_000,
            max_in_flight: 128,
            max_idle: 16,
            max_queue: 0,
            queue_timeout_ms: 250,
            retries: 0,
            retry_budget_ms: 5_000,
            ca_file: None,
        }
    }
}

const MAX_TARGETS: usize = u8::MAX as usize + 1;

impl Config {
    pub fn session(url: String, timeout_ms: u64, max_in_flight: usize) -> Self {
        Self {
            header_timeout_ms: timeout_ms,
            max_in_flight,
            ..Self::single(url)
        }
    }
    pub fn single(url: String) -> Self {
        Self {
            targets: vec![url],
            ..Self::default()
        }
    }

    pub fn prepare(mut self, base: &Path) -> Result<Pool, String> {
        if !(1..=MAX_TARGETS).contains(&self.targets.len()) {
            return Err(
                "targets: expected 1..=256 origins, e.g. [\"http://127.0.0.1:9001\"]".into(),
            );
        }
        if self.random_ties && self.balance != Balance::LeastConn {
            return Err("random_ties requires balance = \"least_conn\"".into());
        }
        let health = probe::Policy::prepare(&self)?;
        let passive = passive::Policy::prepare(&self)?;
        if passive.is_none() {
            self.fail_timeout_ms.get_or_insert(5000);
        }
        for (value, name) in [
            (self.health_interval_ms, "health_interval_ms"),
            (self.connect_timeout_ms, "connect_timeout_ms"),
            (self.header_timeout_ms, "header_timeout_ms"),
            (self.idle_timeout_ms, "idle_timeout_ms"),
            (self.queue_timeout_ms, "queue_timeout_ms"),
            (self.retry_budget_ms, "retry_budget_ms"),
        ]
        .into_iter()
        .chain(self.fail_timeout_ms.map(|ms| (ms, "fail_timeout_ms")))
        .chain(self.fail_duration_ms.map(|ms| (ms, "fail_duration_ms")))
        .chain(
            self.unhealthy_latency_ms
                .map(|ms| (ms, "unhealthy_latency_ms")),
        )
        .chain(self.health_timeout_ms.map(|ms| (ms, "health_timeout_ms")))
        {
            if !(1..=3_600_000).contains(&value) {
                return Err(format!("{name}: expected 1..=3600000, e.g. 5000"));
            }
        }
        if !(1..=65_536).contains(&self.max_in_flight)
            || self.max_idle > 65_536
            || self.max_queue > 65_536
            || self.retries > 8
        {
            return Err(
                "max_in_flight: 1..=65536, max_idle / max_queue: 0..=65536, retries: 0..=8".into(),
            );
        }
        let mut targets = Vec::new();
        for (i, url) in self.targets.iter().enumerate() {
            let mut target = Target::parse(url, self.max_in_flight).ok_or_else(|| {
                format!("targets[{i}]: expected HTTP(S) or h2c origin, e.g. http://127.0.0.1:9001")
            })?;
            if targets
                .iter()
                .any(|other: &Arc<Target>| other.origin == target.origin)
            {
                return Err(format!(
                    "targets[{i}]: duplicate origin, use distinct ports or hosts"
                ));
            }
            target.index = i;
            targets.push(Arc::new(target));
        }
        if self.ca_file.is_some()
            && !targets
                .iter()
                .any(|t| t.origin.scheme_str() == Some("https"))
        {
            return Err("ca_file: requires an https:// target".into());
        }
        let observer = Arc::new(OnceLock::new());
        let clients = Clients::new(&self, base, observer.clone())?;
        Ok(Pool {
            observer,
            clients,
            targets,
            health,
            passive,
            cursor: AtomicUsize::new(0),
            queue: Semaphore::new(self.max_queue),
            available: Arc::new(Notify::new()),
            stop: CancellationToken::new(),
            config: self,
        })
    }
}

// Zero is eligible. A passive-only exclusion uses a relative deadline.
// An actively checked target stays down until a fresh probe succeeds.
const ACTIVE_DOWN: u64 = 1 << 63;

struct Target {
    index: usize,
    next_log: [AtomicU64; 2],
    origin: Uri,
    h2c: bool,
    slots: Arc<crate::lifetime::Slots>,
    plain_host: Option<HeaderValue>,
    started: Instant,
    retry_at: AtomicU64,
    probes: probe::Tracker,
}

impl Target {
    fn parse(url: &str, slots: usize) -> Option<Self> {
        let (scheme, rest) = url.split_once("://")?;
        let h2c = scheme == "h2c";
        let scheme = match scheme {
            "http" | "h2c" => "http",
            "https" => "https",
            _ => return None,
        };
        let authority = rest.strip_suffix('/').unwrap_or(rest);
        if authority.contains(['@', '/', '#', '?']) {
            return None;
        }
        let origin = Uri::builder()
            .scheme(scheme)
            .authority(authority)
            .path_and_query("/")
            .build()
            .ok()?;
        let host = origin.host()?;
        let suffix = authority.strip_prefix(host)?;
        if !suffix.is_empty() && (origin.port_u16()? == 0 || !suffix.starts_with(':')) {
            return None;
        }
        let name = host.trim_start_matches('[').trim_end_matches(']');
        rustls::pki_types::ServerName::try_from(name).ok()?;
        // Match hyper-util's H1 Host formatting. HTTPS still chooses H1/H2 at ALPN.
        let plain_host = if scheme == "http" && !h2c {
            Some(match origin.port().filter(|port| port.as_u16() != 80) {
                Some(port) => HeaderValue::try_from(format!("{host}:{port}")).ok()?,
                None => HeaderValue::from_str(host).ok()?,
            })
        } else {
            None
        };
        Some(Self {
            index: 0,
            next_log: Default::default(),
            origin,
            h2c,
            slots: crate::lifetime::Slots::new(slots),
            plain_host,
            started: Instant::now(),
            retry_at: AtomicU64::new(0),
            probes: probe::Tracker::default(),
        })
    }

    fn elapsed_ms(&self) -> u64 {
        self.started.elapsed().as_millis() as u64
    }

    fn healthy(&self, pool: &Pool) -> bool {
        if let Some(policy) = &pool.passive {
            return policy.eligible(pool, self);
        }
        loop {
            let stamp = self.retry_at.load(Relaxed);
            if stamp == 0 {
                return true;
            }
            if stamp >= ACTIVE_DOWN || stamp > self.elapsed_ms() {
                return false;
            }
            if self
                .retry_at
                .compare_exchange(stamp, 0, Relaxed, Relaxed)
                .is_ok()
            {
                pool.transition(self, true, "passive_expired");
                return true;
            }
        }
    }

    fn failed(&self, pool: &Pool, reason: &'static str) {
        // Still record the transport error or 5xx at the call site. When
        // disabled, even a probe already in flight keeps its original epoch.
        if !pool.config.passive_health {
            return;
        }
        // A passive failure during a probe supersedes its response, even
        // when this target was already excluded at the start of the probe.
        let previous = self
            .retry_at
            .try_update(Relaxed, Relaxed, |stamp| {
                Some(if pool.health.is_some() {
                    ACTIVE_DOWN | stamp.wrapping_add(1)
                } else {
                    stamp.max(
                        self.elapsed_ms() + pool.config.fail_timeout_ms.expect("legacy exclusion"),
                    )
                })
            })
            .unwrap();
        if previous == 0 {
            pool.transition(self, false, reason);
        }
    }

    fn checked(&self, pool: &Pool, before: u64, ok: bool) -> bool {
        if let Some(policy) = &pool.passive {
            return policy.checked(pool, self, before, ok);
        }
        let next = if ok { 0 } else { ACTIVE_DOWN };
        if (before == 0) != ok
            && self
                .retry_at
                .compare_exchange(before, next, Relaxed, Relaxed)
                .is_ok()
        {
            pool.transition(self, ok, if ok { "probe_success" } else { "probe_failure" });
            true
        } else {
            false
        }
    }

    fn route(&self, req: &mut Request<Body>) {
        if let Some(host) = &self.plain_host {
            req.headers_mut().insert(HOST, host.clone());
            if req.headers().contains_key(TE) {
                req.headers_mut()
                    .insert(CONNECTION, HeaderValue::from_static("TE"));
            }
        }
        let mut parts = std::mem::take(req.uri_mut()).into_parts();
        parts.scheme = self.origin.scheme().cloned();
        parts.authority = self.origin.authority().cloned();
        *req.uri_mut() = Uri::from_parts(parts).expect("validated origin and path");
        *req.version_mut() = if self.h2c {
            Version::HTTP_2
        } else {
            Version::HTTP_11
        };
    }
}

#[derive(Clone, Copy, PartialEq)]
enum Pass {
    Business { preserve_host: bool },
    Legacy,
    Session,
}

pub struct Pool {
    observer: Arc<OnceLock<Observer>>,
    config: Config,
    clients: Clients,
    targets: Vec<Arc<Target>>,
    health: Option<Arc<probe::Policy>>,
    passive: Option<Box<passive::Policy>>,
    cursor: AtomicUsize,
    queue: Semaphore,
    available: Arc<Notify>,
    stop: CancellationToken,
}

impl Drop for Pool {
    fn drop(&mut self) {
        self.stop.cancel();
    }
}

// The slot belongs to the entire transfer, including streaming and upgrades.
struct Lease {
    slot: Option<crate::lifetime::Permit>,
    available: Option<Arc<Notify>>,
}

impl Drop for Lease {
    fn drop(&mut self) {
        drop(self.slot.take());
        if let Some(queue) = &self.available {
            queue.notify_one();
        }
    }
}

impl Pool {
    // The caller checks named service identity before start(). Never share
    // clients, permits, jobs or TLS state; copy only a snapshot of exclusions.
    pub fn inherit_exclusions(&self, old: &Self) {
        if self.observer.get().is_some()
            || self.config != old.config
            || self
                .targets
                .iter()
                .any(|t| t.origin.scheme_str() != Some("http"))
        {
            return;
        }
        for (new, previous) in self.targets.iter().zip(&old.targets) {
            if let Some(policy) = &self.passive {
                policy.inherit(old, previous, new);
                continue;
            }
            let stamp = previous.retry_at.load(Relaxed);
            if stamp >= ACTIVE_DOWN {
                new.retry_at.store(ACTIVE_DOWN, Relaxed);
                new.probes.inherited();
            } else if let Some(left) = stamp.checked_sub(previous.elapsed_ms())
                && left > 0
            {
                new.retry_at.store(new.elapsed_ms() + left, Relaxed);
            }
        }
    }

    pub fn start(self: &Arc<Self>, id: usize, generation: u64, counters: Arc<Counters>) {
        if self
            .observer
            .set(Observer {
                generation,
                pool: id,
                counters: counters.clone(),
            })
            .is_err()
        {
            return;
        }
        counters.health_inherited_total.fetch_add(
            self.targets.iter().filter(|t| !t.healthy(self)).count() as u64,
            Relaxed,
        );
        let Some(health) = &self.health else { return };
        let interval = Duration::from_millis(self.config.health_interval_ms);
        let budget = self.config.health_timeout_ms.map(Duration::from_millis);
        for target in &self.targets {
            let target = target.clone();
            let stop = self.stop.clone();
            let clients = self.clients.clone();
            let policy = health.clone();
            let owner = Arc::downgrade(self);
            let counters = counters.clone();
            tokio::spawn(async move {
                let probe = async {
                    loop {
                        let guard = Probe::start(&counters);
                        let deadline = budget.map(|d| Instant::now() + d);
                        let before = target.retry_at.load(Relaxed);
                        let mut req = policy.request();
                        target.route(&mut req);
                        // Drop Incoming after classifying the final headers. A slow
                        // body never holds the loop open or changes the decision.
                        let outcome = clients
                            .request(req, target.h2c, false, deadline)
                            .await
                            .map(|r| policy.matches(r.status()));
                        if let Some(pool) = owner.upgrade() {
                            target.probe_finished(&pool, before, outcome);
                        }
                        drop(guard);
                        sleep(interval).await;
                    }
                };
                tokio::select! {
                    biased;
                    _ = stop.cancelled() => {},
                    _ = probe => {},
                }
            });
        }
    }

    pub fn stop(&self) {
        self.stop.cancel();
    }

    pub fn in_use(&self) -> usize {
        self.targets
            .iter()
            .map(|t| self.config.max_in_flight - t.slots.available_permits())
            .sum()
    }

    // After a reload, a response body or upgraded tunnel can outlive both
    // the generation and its pool. Observe remaining permits without keeping
    // the retired pool, its idle sockets or its clients alive.
    pub fn retired_slots(&self) -> Vec<(std::sync::Weak<crate::lifetime::Slots>, usize)> {
        self.targets
            .iter()
            .map(|t| (Arc::downgrade(&t.slots), self.config.max_in_flight))
            .collect()
    }

    pub fn waiting(&self) -> usize {
        self.config.max_queue - self.queue.available_permits()
    }

    fn transition(&self, target: &Target, healthy: bool, reason: &'static str) {
        if let Some(observer) = self.observer.get() {
            observer.transition(target, healthy, reason);
        }
        if self.config.max_queue > 0 {
            self.available.notify_waiters();
        }
    }

    fn observation(&self) -> &Observer {
        // A standalone pool may be used without starting its background tasks.
        self.observer.get_or_init(|| Observer {
            generation: 0,
            pool: 0,
            counters: Arc::default(),
        })
    }

    pub fn health(&self) -> impl Iterator<Item = bool> + '_ {
        self.targets.iter().map(|target| target.healthy(self))
    }

    pub fn healthy(&self) -> usize {
        self.targets.iter().filter(|t| t.healthy(self)).count()
    }

    fn lease(&self, target: &Target) -> Option<Lease> {
        Some(Lease {
            slot: Some(target.slots.try_acquire()?),
            available: (self.config.max_queue != 0).then(|| self.available.clone()),
        })
    }

    fn select(&self) -> Option<(&Target, Lease)> {
        // Singleton pools have no balancing state to update.
        if let [target] = self.targets.as_slice() {
            if !target.healthy(self) {
                return None;
            }
            return Some((target, self.lease(target)?));
        }

        let balance = &self.config.balance;
        if *balance == Balance::Random || self.config.random_ties {
            return self.sample(|n| fastrand::usize(..n));
        }
        let count = self.targets.len();
        let first = if *balance == Balance::First {
            0
        } else {
            self.cursor.fetch_add(1, Relaxed) % count
        };
        let targets = self.targets[first..].iter().chain(&self.targets[..first]);
        if *balance == Balance::LeastConn {
            let best = targets
                .clone()
                .filter(|t| t.healthy(self))
                .min_by_key(|t| self.config.max_in_flight - t.slots.available_permits())?;
            if let Some(lease) = self.lease(best) {
                return Some((best, lease));
            }
        }
        for (skipped, t) in targets.enumerate() {
            if t.healthy(self)
                && let Some(lease) = self.lease(t)
            {
                // A contiguous local scan cannot miss an available target
                // when another request advances the shared cursor. Charge
                // skipped positions too, avoiding a bias towards successors.
                if skipped > 0 && *balance == Balance::RoundRobin {
                    self.cursor.fetch_add(skipped, Relaxed);
                }
                return Some((t, lease));
            }
        }
        None
    }

    // Sample just the eligible set, never a start offset in the full
    // ring. Every target has the same slot limit, so most free = least busy.
    fn sample(&self, mut draw: impl FnMut(usize) -> usize) -> Option<(&Target, Lease)> {
        let mut choices = [0u8; MAX_TARGETS];
        let mut n = 0;
        let mut best = 0;
        for target in &self.targets {
            if !target.healthy(self) {
                continue;
            }
            let free = target.slots.available_permits();
            if free == 0 || free < best {
                continue;
            }
            if self.config.random_ties && free > best {
                best = free;
                n = 0;
            }
            choices[n] = target.index as u8;
            n += 1;
        }
        while n > 0 {
            let slot = if n == 1 { 0 } else { draw(n) };
            let t = &self.targets[choices[slot] as usize];
            if t.healthy(self)
                && let Some(lease) = self.lease(t)
            {
                return Some((t, lease));
            }
            // Lost a race to another request or a health transition.
            n -= 1;
            choices[slot] = choices[n];
        }
        // All tied minima raced. A busier target may still have capacity.
        if best != 0 {
            for t in &self.targets {
                if t.healthy(self)
                    && let Some(lease) = self.lease(t)
                {
                    return Some((t, lease));
                }
            }
        }
        None
    }

    async fn acquire(&self) -> Result<(&Target, Lease), Failure> {
        if let Some(result) = self.select() {
            return Ok(result);
        }
        if self.healthy() == 0 {
            return Err(Failure::NoHealthy);
        }
        let _waiting = self.queue.try_acquire().map_err(|_| Failure::Limit)?;
        self.observation()
            .counters
            .upstream_queued_total
            .fetch_add(1, Relaxed);
        timeout(Duration::from_millis(self.config.queue_timeout_ms), async {
            loop {
                let ready = self.available.notified();
                tokio::pin!(ready);
                ready.as_mut().enable();
                // Register before selection so a newly freed target or an
                // expiring window can wake us even if every other slot is held.
                let wake = self.passive.as_ref().and_then(|p| p.next_expiry());
                if self.healthy() == 0 {
                    return Err(Failure::NoHealthy);
                }
                if let Some(result) = self.select() {
                    return Ok(result);
                }
                if let Some(when) = wake {
                    let _ = timeout_at(when, ready).await;
                } else {
                    ready.await;
                }
            }
        })
        .await
        .unwrap_or(Err(Failure::QueueTimeout))
    }

    pub fn all_http1(&self) -> bool {
        self.targets.iter().all(|t| t.plain_host.is_some())
    }

    pub async fn send(
        &self,
        req: Request<Body>,
        peer: SocketAddr,
        tls: bool,
        preserve_host: bool,
    ) -> Response<Body> {
        self.forward(req, peer, tls, Pass::Business { preserve_host })
            .await
    }

    pub fn send_auth(
        &self,
        req: Request<Body>,
        peer: SocketAddr,
        tls: bool,
        session: bool,
    ) -> impl Future<Output = Response<Body>> {
        self.forward(
            req,
            peer,
            tls,
            if session { Pass::Session } else { Pass::Legacy },
        )
    }

    async fn forward(
        &self,
        mut req: Request<Body>,
        peer: SocketAddr,
        tls: bool,
        pass: Pass,
    ) -> Response<Body> {
        let auth = !matches!(pass, Pass::Business { .. });
        let preserve_host = matches!(
            pass,
            Pass::Session
                | Pass::Business {
                    preserve_host: true
                }
        );
        if req.method() == Method::CONNECT || !req.uri().path().starts_with('/') {
            return reply(400, "unsupported request target");
        }
        let ws = websocket(req.headers());
        if ws
            && (req.method() != Method::GET
                || req.version() != Version::HTTP_11
                || !req.body().is_end_stream())
        {
            return reply(400, "invalid upgrade");
        }
        let upgrade = if ws {
            let Some(lifetime) = req.extensions_mut().remove::<crate::TunnelLifetime>() else {
                return reply(400, "unavailable upgrade");
            };
            Some((hyper::upgrade::on(&mut req), lifetime))
        } else {
            None
        };
        let identity = req.extensions_mut().remove::<crate::route::Identity>();
        let verified = req.extensions_mut().remove::<crate::route::Verified>();
        req.extensions_mut().clear();
        forward_headers(&mut req, peer, tls, ws, auth);
        // The reserved name is always stripped from untrusted headers and
        // trailers. Only a verified request can restore it, even if nominated
        // by Connection. Never store the identity on a connection or pool.
        if let Some(identity) = identity {
            req.headers_mut()
                .insert(crate::route::USER_HEADER, identity.0);
        }
        if let Some(v) = verified {
            v.inject(req.headers_mut());
        }
        if preserve_host && !req.headers().contains_key("x-forwarded-host") {
            return reply(400, "missing authority");
        }

        // Clone just the head, and only when a second empty request is possible.
        let retry = self.config.retries > 0
            && !ws
            && req.body().is_end_stream()
            && matches!(*req.method(), Method::GET | Method::HEAD | Method::OPTIONS);
        let deadline =
            retry.then(|| Instant::now() + Duration::from_millis(self.config.retry_budget_ms));
        let (replay, mut request) = if retry {
            let (parts, body) = req.into_parts();
            let first = Request::from_parts(parts.clone(), body);
            (Some(parts), first)
        } else {
            (None, req)
        };
        let observation = self.observation();
        let counters = &observation.counters;
        for attempt in 0..=self.config.retries {
            let mut selected = None;
            let run = async {
                let (target, lease) = self.acquire().await?;
                if target.h2c && ws {
                    return Err(Failure::Upload);
                }
                if deadline.is_some_and(|end| Instant::now() >= end) {
                    return Err(Failure::Budget);
                }
                selected = Some(target);
                Trace::update(|trace| {
                    trace.pool = Some(observation.pool);
                    trace.target = Some(target.index);
                    trace.retries += usize::from(attempt > 0);
                });
                counters.attempts_total.fetch_add(1, Relaxed);
                if attempt > 0 {
                    counters.retries_total.fetch_add(1, Relaxed);
                }
                target.route(&mut request);
                // The URI still pins the destination and pool key. forward_headers
                // stripped client forwarding fields and rebuilt this from validated authority.
                if preserve_host {
                    let host = request.headers()["x-forwarded-host"].clone();
                    request.headers_mut().insert(HOST, host);
                }
                // Exclude gateway and queue time. Successful RoundTrip ends
                // at final headers even if the response body later fails.
                let window = self.passive.as_deref().filter(|_| !auth);
                let started = window.and_then(passive::Policy::begin);
                let response = self.clients.request(request, target.h2c, ws, None).await?;
                if let Some(policy) = window {
                    policy.headers(self, target, response.status(), started);
                }
                if response.status().is_server_error() {
                    let reason = Failure::ServerError.record(counters);
                    // Every session check must ask the gateway again. Its 5xx
                    // can describe one session, not the health of all users.
                    if pass != Pass::Session {
                        target.failed(self, reason);
                    }
                }
                Ok((response, lease))
            };
            // Never restart this clock at a retry or after queue admission.
            let result = if let Some(deadline) = deadline {
                timeout_at(deadline, run)
                    .await
                    .unwrap_or(Err(Failure::Budget))
            } else {
                run.await
            };
            match result {
                Ok((mut res, lease)) => {
                    let idle = Duration::from_millis(self.config.idle_timeout_ms);
                    let switching = res.status() == StatusCode::SWITCHING_PROTOCOLS;
                    if switching {
                        let Some((downstream, lifetime)) =
                            upgrade.filter(|_| websocket(res.headers()))
                        else {
                            Failure::InvalidUpgrade.record(counters);
                            return reply(502, "invalid upstream upgrade");
                        };
                        let upstream = hyper::upgrade::on(&mut res);
                        transport::relay(downstream, upstream, lease, idle, lifetime);
                        Fields::Response.filter(res.headers_mut());
                        set_upgrade(res.headers_mut());
                        return res.map(|_| empty());
                    }
                    // A gateway 2xx is consumed privately by Policy::verify, never
                    // sent to the client. Retain its allowed source names only
                    // until extraction, after Connection nominations are removed.
                    if pass == Pass::Session && res.status().is_success() {
                        Fields::Gateway.filter(res.headers_mut());
                    } else {
                        Fields::Response.filter(res.headers_mut());
                    }
                    return res
                        .map(|body| StreamingBody::wrap(body, lease, idle, counters.clone()));
                }
                Err(error) => {
                    if selected.is_none() && attempt == 0 {
                        Trace::update(|trace| {
                            trace.pool = Some(observation.pool);
                            trace.target = None;
                        });
                    }
                    let reason = error.record(counters);
                    if let Some(target) = selected
                        && pass != Pass::Session
                        && error.retryable()
                    {
                        if let Some(policy) = &self.passive
                            && !auth
                        {
                            policy.transport(self, target);
                        } else {
                            target.failed(self, reason);
                        }
                    }
                    if let Some(parts) = &replay
                        && attempt < self.config.retries
                        && error.retryable()
                        && deadline.is_some_and(|end| Instant::now() < end)
                    {
                        request = Request::from_parts(parts.clone(), empty());
                        continue;
                    }
                    return reply(error.status(), "upstream unavailable");
                }
            }
        }
        unreachable!()
    }
}

fn empty() -> Body {
    Empty::new().map_err(|never| match never {}).boxed_unsync()
}

fn has_token(headers: &HeaderMap, name: HeaderName, token: &str) -> bool {
    headers
        .get_all(name)
        .iter()
        .filter_map(|value| value.to_str().ok())
        .flat_map(|value| value.split(','))
        .any(|t| t.trim().eq_ignore_ascii_case(token))
}

fn websocket(headers: &HeaderMap) -> bool {
    has_token(headers, CONNECTION, "upgrade") && has_token(headers, UPGRADE, "websocket")
}

fn set_upgrade(headers: &mut HeaderMap) {
    headers.insert(CONNECTION, HeaderValue::from_static("Upgrade"));
    headers.insert(UPGRADE, HeaderValue::from_static("websocket"));
}

#[derive(Clone, Copy)]
enum Fields {
    Request { auth: bool },
    Response,
    Gateway,
    Trailers,
}

impl Fields {
    fn discard(self, name: &str) -> bool {
        if (!matches!(self, Self::Gateway) && crate::route::identity_field(name))
            || matches!(
                name,
                "connection"
                    | "keep-alive"
                    | "proxy-connection"
                    | "proxy-authentication-info"
                    | "proxy-authenticate"
                    | "proxy-authorization"
                    | "te"
                    | "transfer-encoding"
                    | "upgrade"
                    | "http2-settings"
            )
        {
            return true;
        }
        if matches!(self, Self::Response | Self::Gateway) {
            return false;
        }
        if name.starts_with("x-forwarded-") {
            return !(matches!(self, Self::Request { auth: true })
                && matches!(name, "x-forwarded-uri" | "x-forwarded-method"));
        }
        matches!(
            name,
            "x-real-ip" | "forwarded" | "true-client-ip" | "cf-connecting-ip"
        ) || (matches!(self, Self::Trailers)
            && matches!(
                name,
                "host" | "content-length" | "authorization" | "cookie" | "set-cookie" | "trailer"
            ))
    }

    fn filter(self, headers: &mut HeaderMap) {
        // Classify each distinct key once. Do not mutate until every
        // Connection field line has been examined, even if self-nominated.
        let mut discard = Vec::new();
        for name in headers.keys() {
            if name == CONNECTION {
                discard.extend(
                    headers
                        .get_all(CONNECTION)
                        .iter()
                        .flat_map(|v| v.as_bytes().split(|b| *b == b','))
                        .filter_map(|field| HeaderName::from_bytes(field.trim_ascii()).ok()),
                );
            }
            if self.discard(name.as_str()) {
                discard.push(name.clone());
            }
        }
        for name in discard {
            headers.remove(name);
        }
    }
}

fn forward_headers(req: &mut Request<Body>, peer: SocketAddr, tls: bool, ws: bool, auth: bool) {
    const FORWARDED_HOST: HeaderName = HeaderName::from_static("x-forwarded-host");
    const FORWARDED_FOR: HeaderName = HeaderName::from_static("x-forwarded-for");
    const FORWARDED_PROTO: HeaderName = HeaderName::from_static("x-forwarded-proto");

    // Move the inbound Host out before removing Connection nominations.
    // Hyper will supply the target authority when it sends the request.
    let field = req.headers_mut().remove(HOST);
    let host = req
        .uri()
        .authority()
        .and_then(|h| HeaderValue::from_str(h.as_str()).ok())
        .or(field);
    let headers = req.headers_mut();
    let trailers = has_token(headers, TE, "trailers");
    Fields::Request { auth }.filter(headers);
    if let Some(host) = host {
        headers.insert(FORWARDED_HOST, host);
    }
    // The request owns its IP string. Give that same storage to HeaderValue.
    let mut ip = String::with_capacity(if peer.is_ipv4() { 15 } else { 39 });
    write!(ip, "{}", peer.ip()).unwrap();
    headers.insert(FORWARDED_FOR, HeaderValue::try_from(ip).unwrap());
    headers.insert(
        FORWARDED_PROTO,
        HeaderValue::from_static(if tls { "https" } else { "http" }),
    );
    if ws {
        set_upgrade(headers);
    } else if trailers {
        headers.insert(TE, HeaderValue::from_static("trailers"));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn cancelled_before_first_dial_releases_slot_without_connecting() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let addr = listener.local_addr().unwrap();
        let mut cfg = Config::single(format!("http://{addr}"));
        cfg.max_in_flight = 1;
        let pool = cfg.prepare(Path::new(".")).unwrap();
        let mut request = Box::pin(pool.send(Request::new(empty()), addr, false, false));
        std::future::poll_fn(|cx| {
            assert!(request.as_mut().poll(cx).is_pending());
            std::task::Poll::Ready(())
        })
        .await;
        assert_eq!(pool.targets[0].slots.available_permits(), 0);
        drop(request);
        tokio::task::yield_now().await;
        assert!(pool.select().is_some());
        assert_eq!(
            listener.accept().unwrap_err().kind(),
            std::io::ErrorKind::WouldBlock
        );
    }

    #[test]
    fn gateway_trust_stops_at_the_private_response() {
        let mut headers = HeaderMap::new();
        for key in ["remote-user", "remote-groups", "x-authenticated-user"] {
            headers.insert(key, HeaderValue::from_static("one"));
        }
        let mut unrelated = headers.clone();
        Fields::Response.filter(&mut unrelated);
        assert_eq!(unrelated.len(), 2);
        assert!(unrelated.contains_key("remote-groups"));
        headers.append(CONNECTION, HeaderValue::from_static("Remote-User"));
        headers.append(
            CONNECTION,
            HeaderValue::from_static("Connection, Remote-Groups"),
        );
        Fields::Gateway.filter(&mut headers);
        assert_eq!(headers.len(), 1);
        assert!(headers.contains_key("x-authenticated-user"));
        Fields::Response.filter(&mut headers);
        assert!(headers.is_empty());
    }

    #[test]
    fn host_follows_selected_target_and_transport() {
        for (url, expected) in [
            ("http://origin.test:80", Some("origin.test")),
            ("http://origin.test:8080", Some("origin.test:8080")),
            ("http://[::1]:8080/", Some("[::1]:8080")),
            ("https://origin.test:8443", None),
            ("h2c://origin.test:8000", None),
        ] {
            let mut req = Request::new(empty());
            let target = Target::parse(url, 1).unwrap();
            target.route(&mut req);
            assert_eq!(
                req.headers().get(HOST).map(|v| v.to_str().unwrap()),
                expected
            );
        }
    }

    #[test]
    fn only_configured_origins() {
        for url in [
            "ftp://example.org",
            "http://",
            "https://user:pass@example.org",
            "https://foo:0",
            "http://foo:bad",
            "http://foo:65536",
            "http://foo?token",
            "http://foo#fragment",
            "http://foo/path",
            "http://foo//",
            "http://foo:",
        ] {
            assert!(Target::parse(url, 1).is_none(), "accepted {url}");
        }
        let target = Target::parse("h2c://[::1]:9000/", 1).unwrap();
        let mut req = Request::builder()
            .uri("https://elsewhere/real?q=123")
            .body(empty())
            .unwrap();
        target.route(&mut req);
        assert_eq!(req.uri(), "http://[::1]:9000/real?q=123");
        assert_eq!(req.version(), Version::HTTP_2);
    }

    #[test]
    fn strips_repeated_identity_from_client_and_origin_including_trailers() {
        for fields in [
            Fields::Request { auth: false },
            Fields::Request { auth: true },
            Fields::Response,
            Fields::Trailers,
        ] {
            let mut fields_map = HeaderMap::new();
            for value in ["untrusted", "duplicate"] {
                for name in [
                    crate::route::USER_HEADER,
                    "x_authenticated_user",
                    "x-authenticated_user",
                    "x_authenticated-user",
                ] {
                    fields_map.append(name, HeaderValue::from_static(value));
                }
            }
            fields.filter(&mut fields_map);
            assert!(fields_map.is_empty());
        }
    }

    #[test]
    fn ignores_untrusted_forwarding_and_all_hop_header_lines() {
        let mut req = Request::builder()
            .header("Connection", "foo, keep-alive")
            .header("Connection", "bar")
            .header("Foo", "one")
            .header("Bar", "two")
            .header("host", "example.org")
            .header("X-Forwarded-For", "unknown")
            .header("X-Forwarded-Uri", "/fake")
            .header("TE", "trailers")
            .body(empty())
            .unwrap();
        forward_headers(
            &mut req,
            "127.0.0.1:5000".parse().unwrap(),
            true,
            false,
            false,
        );
        let headers = req.headers();
        assert!(!headers.contains_key("foo"));
        assert!(!headers.contains_key("bar"));
        assert!(!headers.contains_key("x-forwarded-uri"));
        assert_eq!(headers["x-forwarded-for"], "127.0.0.1");
        assert_eq!(headers["x-forwarded-host"], "example.org");
        assert_eq!(headers["x-forwarded-proto"], "https");
        assert_eq!(headers[TE], "trailers");
    }

    #[test]
    fn filter_all_lines_with_different_scopes() {
        for scope in [
            Fields::Request { auth: false },
            Fields::Request { auth: true },
            Fields::Response,
            Fields::Trailers,
        ] {
            let mut h = HeaderMap::new();
            for key in [
                "x-forwarded-uri",
                "x-forwarded-method",
                "x-forwarded-host",
                "x-real-ip",
                "proxy-authentication-info",
                "keep-alive",
                "http2-settings",
                "cookie",
                "authorization",
                "x-first",
                "x-last",
                "x-preserve",
            ] {
                h.append(key, HeaderValue::from_static("one"));
                h.append(key, HeaderValue::from_static("two"));
            }
            h.append(CONNECTION, HeaderValue::from_static("Connection, X-First"));
            h.append(CONNECTION, HeaderValue::from_static("x-LAST, te"));
            scope.filter(&mut h);
            for key in [
                "connection",
                "x-first",
                "x-last",
                "keep-alive",
                "proxy-authentication-info",
                "http2-settings",
            ] {
                assert!(!h.contains_key(key));
            }
            assert_eq!(h.get_all("x-preserve").iter().count(), 2);
            assert_eq!(
                h.contains_key("x-real-ip"),
                matches!(scope, Fields::Response)
            );
            assert_eq!(h.contains_key("cookie"), !matches!(scope, Fields::Trailers));
            assert_eq!(
                h.contains_key("x-forwarded-uri"),
                matches!(scope, Fields::Response | Fields::Request { auth: true })
            );
        }
    }

    #[test]
    fn address_is_per_request_and_uses_original_authority() {
        for addr in [
            "[2001:db8::a]:513",
            "[::ffff:192.0.2.5]:443",
            "192.0.2.33:8000",
        ] {
            let peer = addr.parse::<SocketAddr>().unwrap();
            let mut req = Request::builder()
                .uri("https://example.test:8443/abc?x=2")
                .header("host", "example.test:8443")
                .header(CONNECTION, "Host")
                .header("x-forwarded-for", "untrusted")
                .body(empty())
                .unwrap();
            forward_headers(&mut req, peer, true, false, false);
            assert_eq!(req.headers()["x-forwarded-host"], "example.test:8443");
            assert_eq!(req.headers()["x-forwarded-for"], peer.ip().to_string());
            assert!(!req.headers().contains_key(HOST));
        }
    }

    #[tokio::test]
    async fn least_busy_and_queue_recovery() {
        let pool = Config {
            targets: vec!["http://a".into(), "http://b".into()],
            balance: Balance::LeastConn,
            max_in_flight: 2,
            max_queue: 1,
            ..Default::default()
        }
        .prepare(Path::new("."))
        .unwrap();
        let (first, permit1) = pool.acquire().await.unwrap();
        let (second, permit2) = pool.acquire().await.unwrap();
        let (_, permit3) = pool.acquire().await.unwrap();
        let (_, permit4) = pool.acquire().await.unwrap();
        assert_ne!(first.origin, second.origin);
        let pending = pool.acquire();
        tokio::pin!(pending);
        assert!(futures_util::poll!(&mut pending).is_pending());
        assert!(matches!(pool.acquire().await, Err(Failure::Limit)));
        drop(permit1);
        assert_eq!(pending.await.unwrap().0.origin, first.origin);
        drop((permit2, permit3, permit4));
    }

    fn three(balance: Balance, random_ties: bool) -> Pool {
        Config {
            targets: ["a", "b", "c"].map(|h| format!("http://{h}")).into(),
            balance,
            random_ties,
            max_in_flight: 2,
            ..Default::default()
        }
        .prepare(Path::new("."))
        .unwrap()
    }

    #[test]
    fn round_robin_charges_skips_and_first_returns_to_primary() {
        for excluded in 0..3 {
            let pool = three(Balance::RoundRobin, false);
            let choose = || pool.select().unwrap().0.index;
            assert_eq!([(); 3].map(|_| choose()), [0, 1, 2]);
            let t = &pool.targets[excluded];
            t.failed(&pool, "test");
            let live: Vec<_> = (0..3).filter(|&i| i != excluded).collect();
            assert_eq!([(); 12].map(|_| choose()).as_slice(), live.repeat(6));
            t.retry_at.store(0, Relaxed);
            let mut recovered = [(); 3].map(|_| choose());
            recovered.sort();
            assert_eq!(recovered, [0, 1, 2]);

            let first = three(Balance::First, false);
            first.targets[excluded].failed(&first, "test");
            for _ in 0..4 {
                assert_eq!(first.select().unwrap().0.index, live[0]);
            }
            first.targets[excluded].retry_at.store(0, Relaxed);
            assert_eq!(first.select().unwrap().0.index, 0);
        }
    }

    #[test]
    fn sample_is_uniform_over_eligible_indices_and_random_ties_only() {
        for ties in [false, true] {
            let pool = three(
                if ties {
                    Balance::LeastConn
                } else {
                    Balance::Random
                },
                ties,
            );
            // For all eligibility masks, exercise every possible random
            // index. No run of unavailable targets increases another's odds.
            for mask in 0..8 {
                let mut live = Vec::new();
                for t in &pool.targets {
                    let down = mask & (1 << t.index) != 0;
                    t.retry_at
                        .store(if down { ACTIVE_DOWN } else { 0 }, Relaxed);
                    if !down {
                        live.push(t.index);
                    }
                }
                if live.is_empty() {
                    assert!(pool.select().is_none());
                }
                for (i, &expected) in live.iter().enumerate() {
                    let (got, _hold) = pool
                        .sample(|n| {
                            assert_eq!(n, live.len());
                            i
                        })
                        .unwrap();
                    assert_eq!(got.index, expected);
                }
            }
            for t in &pool.targets {
                t.retry_at.store(0, Relaxed);
            }
            let _a = pool.lease(&pool.targets[0]).unwrap();
            let _b1 = pool.lease(&pool.targets[1]).unwrap();
            let _b2 = pool.lease(&pool.targets[1]).unwrap();
            assert_eq!(
                pool.sample(|_| 0).unwrap().0.index,
                if ties { 2 } else { 0 }
            );
            assert_eq!(pool.sample(|n| n - 1).unwrap().0.index, 2);
            assert_eq!(pool.healthy(), 3);
        }
        let legacy = three(Balance::LeastConn, false);
        assert_eq!([(); 3].map(|_| legacy.select().unwrap().0.index), [0, 1, 2]);
        assert!(
            Config {
                random_ties: true,
                ..Config::single("http://a".into())
            }
            .prepare(Path::new("."))
            .is_err()
        );
    }

    #[test]
    fn passive_opt_out_does_not_mutate_probe_state_or_inherit_other_policy() {
        let pool = monitored(Some(500)).prepare(Path::new(".")).unwrap();
        pool.targets[0].failed(&pool, "test");
        assert_eq!(pool.healthy(), 0);
        let new = Config {
            passive_health: false,
            ..monitored(Some(500))
        }
        .prepare(Path::new("."))
        .unwrap();
        new.inherit_exclusions(&pool);
        let t = &new.targets[0];
        t.failed(&new, "test");
        assert_eq!(new.healthy(), 1);
        assert!(t.checked(&new, 0, false));
        t.failed(&new, "test");
        assert_eq!(new.healthy(), 0);
        assert!(t.checked(&new, ACTIVE_DOWN, true));
        assert_eq!(new.healthy(), 1);
    }

    #[test]
    fn largest_random_pool_and_lost_lease() {
        let pool = Config {
            targets: (1..=256).map(|n| format!("http://localhost:{n}")).collect(),
            balance: Balance::Random,
            max_in_flight: 1,
            ..Default::default()
        }
        .prepare(Path::new("."))
        .unwrap();
        assert_eq!(pool.sample(|n| n - 1).unwrap().0.index, 255);
        let mut hold = None;
        let (other, _permit) = pool
            .sample(|_| {
                if hold.is_none() {
                    hold = pool.lease(&pool.targets[0]);
                }
                0
            })
            .unwrap();
        assert_ne!(other.index, 0);
        assert_eq!(pool.in_use(), 2);
    }

    fn monitored(timeout: Option<u64>) -> Config {
        Config {
            health_path: Some("/health".into()),
            health_interval_ms: 50,
            health_timeout_ms: timeout,
            ..Config::single("http://a".into())
        }
    }

    #[test]
    fn probe_budget_validation_and_inheritance() {
        let base = Path::new(".");
        let make = |timeout| monitored(timeout).prepare(base).unwrap();
        for value in [1, 500, 3_600_000] {
            let pool = make(Some(value));
            assert_eq!(pool.config.header_timeout_ms, 30_000);
        }
        for value in [0, 3_600_001, u64::MAX] {
            assert!(monitored(Some(value)).prepare(base).is_err());
        }
        let mut missing = monitored(Some(1));
        missing.health_path = None;
        assert!(missing.prepare(base).is_err());
        let old = make(Some(500));
        old.targets[0].probe_finished(&old, 0, Err(Failure::HeaderTimeout));
        for next in [None, Some(500), Some(501)] {
            let fresh = make(next);
            fresh.inherit_exclusions(&old);
            assert_eq!(fresh.healthy(), usize::from(next != Some(500)));
            assert_eq!(fresh.probe_snapshots().next().unwrap().failures, 0);
        }
    }

    #[test]
    fn probe_outcomes_count_failures_without_duplicate_transitions() {
        let pool = monitored(Some(500)).prepare(Path::new(".")).unwrap();
        let c = &pool.observation().counters;
        let t = &pool.targets[0];
        for failure in [
            Err(Failure::HeaderTimeout),
            Ok(false),
            Err(Failure::Connect),
        ] {
            t.probe_finished(&pool, t.retry_at.load(Relaxed), failure);
        }
        assert_eq!(c.probe_timeouts_total.load(Relaxed), 1);
        assert_eq!(c.probe_failures_total.load(Relaxed), 3);
        assert_eq!(c.health_down_total.load(Relaxed), 1);
        assert_eq!(pool.probe_snapshots().next().unwrap().failures, 3);
        let before = t.retry_at.load(Relaxed);
        t.failed(&pool, "upstream_transport");
        t.probe_finished(&pool, before, Ok(true));
        assert_eq!(pool.healthy(), 0);
        t.probe_finished(&pool, t.retry_at.load(Relaxed), Ok(true));
        assert_eq!(c.health_up_total.load(Relaxed), 1);
        assert_eq!(pool.probe_snapshots().next().unwrap().failures, 0);
        pool.stop();
        t.probe_finished(&pool, 0, Err(Failure::HeaderTimeout));
        assert_eq!(pool.healthy(), 1);
        assert_eq!(c.probe_failures_total.load(Relaxed), 3);
        assert_eq!(c.probe_timeouts_total.load(Relaxed), 1);
    }

    #[test]
    fn stale_probe_and_retired_pool_cannot_revive_target() {
        let make = |url: &str| {
            Config {
                health_path: Some("/health".into()),
                ..Config::single(url.into())
            }
            .prepare(Path::new("."))
            .unwrap()
        };
        let old = make("http://a");
        let target = &old.targets[0];
        target.checked(&old, 0, false);
        let before = target.retry_at.load(Relaxed);
        target.failed(&old, "upstream_transport");
        target.checked(&old, before, true);
        assert_eq!(old.healthy(), 0);

        let current = make("http://a");
        current.inherit_exclusions(&old);
        let changed = make("http://b");
        changed.inherit_exclusions(&old);
        assert_eq!(changed.healthy(), 1);
        target.checked(&old, target.retry_at.load(Relaxed), true);
        assert_eq!(old.healthy(), 1);
        assert_eq!(current.healthy(), 0);
        current.targets[0].checked(&current, ACTIVE_DOWN, true);
        assert_eq!(current.healthy(), 1);

        let tls = make("https://a");
        tls.targets[0].checked(&tls, 0, false);
        let changed = make("https://a");
        changed.inherit_exclusions(&tls);
        assert_eq!(changed.healthy(), 1);
    }

    #[tokio::test]
    async fn queue_cancellation_and_shared_deadline_do_not_evict() {
        let pool = Config {
            max_in_flight: 1,
            max_queue: 1,
            retries: 2,
            retry_budget_ms: 5,
            queue_timeout_ms: 1000,
            ..Config::single("http://127.0.0.1".into())
        }
        .prepare(Path::new("."))
        .unwrap();
        let (_, held) = pool.acquire().await.unwrap();
        {
            let pending = pool.acquire();
            tokio::pin!(pending);
            assert!(futures_util::poll!(&mut pending).is_pending());
            assert_eq!((pool.waiting(), pool.in_use()), (1, 1));
        }
        assert_eq!(pool.waiting(), 0);
        let peer = "127.0.0.1:1234".parse().unwrap();
        assert_eq!(
            pool.send(Request::new(empty()), peer, false, false)
                .await
                .status(),
            504
        );
        let counters = &pool.observation().counters;
        assert_eq!(counters.upstream_retry_budget_total.load(Relaxed), 1);
        assert_eq!(counters.attempts_total.load(Relaxed), 0);
        assert_eq!(pool.healthy(), 1);
        drop(held);
        assert_eq!((pool.waiting(), pool.in_use()), (0, 0));
    }

    #[tokio::test]
    async fn retired_permits_remain_visible_after_pool_drop() {
        let pool = Config::single("http://a".into())
            .prepare(Path::new("."))
            .unwrap();
        let (_, lease) = pool.acquire().await.unwrap();
        let old = pool.retired_slots();
        drop(pool);
        let (weak, capacity) = &old[0];
        assert_eq!(*capacity - weak.upgrade().unwrap().available_permits(), 1);
        drop(lease);
        assert!(weak.upgrade().is_none());
    }

    #[tokio::test]
    async fn refused_dials_only_replay_empty_safe_requests() {
        // Reserve two local ports without listening. No process can claim
        // either between the first dial and the retry.
        let sockets = [(); 2].map(|_| {
            let socket = tokio::net::TcpSocket::new_v4().unwrap();
            socket.bind("127.0.0.1:0".parse().unwrap()).unwrap();
            socket
        });
        let peer = sockets[0].local_addr().unwrap();
        for (method, body, expected) in [
            (Method::GET, empty(), 2),
            (Method::GET, crate::full("payload"), 1),
            (Method::POST, empty(), 1),
        ] {
            let pool = Config {
                targets: sockets
                    .iter()
                    .map(|s| format!("http://{}", s.local_addr().unwrap()))
                    .collect(),
                retries: 1,
                ..Config::default()
            }
            .prepare(Path::new("."))
            .unwrap();
            let req = Request::builder().method(method).body(body).unwrap();
            let (status, trace) = crate::server::TRACE
                .scope(Default::default(), async {
                    let status = pool.send(req, peer, false, false).await.status();
                    (status, crate::server::TRACE.with(std::cell::Cell::get))
                })
                .await;
            assert_eq!(status, 502);
            assert_eq!(trace.failure, Some("upstream_connect_refused"));
            assert_eq!(trace.retries, expected - 1);
            assert_eq!(pool.healthy(), 2 - expected);
            assert_eq!(pool.in_use(), 0);
            let counters = &pool.observation().counters;
            assert_eq!(counters.attempts_total.load(Relaxed), expected as u64);
            assert_eq!(counters.retries_total.load(Relaxed), (expected - 1) as u64);
        }
    }

    #[tokio::test]
    async fn unfinished_upload_is_not_an_origin_timeout() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let peer = listener.local_addr().unwrap();
        let pool = Config {
            header_timeout_ms: 20,
            ..Config::single(format!("http://{peer}"))
        }
        .prepare(Path::new("."))
        .unwrap();
        let upload = http_body_util::StreamBody::new(futures_util::stream::pending::<
            Result<hyper::body::Frame<bytes::Bytes>, crate::BoxError>,
        >())
        .boxed_unsync();
        let req = Request::builder()
            .method(Method::POST)
            .body(upload)
            .unwrap();
        assert_eq!(pool.send(req, peer, false, false).await.status(), 504);
        let c = &pool.observation().counters;
        assert_eq!(c.upstream_upload_timeout_total.load(Relaxed), 1);
        assert_eq!(c.upstream_header_timeout_total.load(Relaxed), 0);
        assert_eq!(pool.healthy(), 1);
        assert_eq!(pool.in_use(), 0);
    }
}
