//! Immutable upstream configuration. No network activity until start() or send().
mod transport;

use std::{
    net::SocketAddr,
    path::{Path, PathBuf},
    sync::{
        Arc,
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
use serde::Deserialize;
use tokio::{
    sync::{Notify, OwnedSemaphorePermit, Semaphore},
    time::{Instant, sleep, timeout, timeout_at},
};
use tokio_util::sync::CancellationToken;
use transport::{Clients, StreamingBody};

use crate::{Body, reply};

#[derive(Default, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Balance {
    #[default]
    RoundRobin,
    LeastConn,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct Config {
    targets: Vec<String>,
    balance: Balance,
    health_path: Option<String>,
    health_interval_ms: u64,
    fail_timeout_ms: u64,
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
            health_path: None,
            health_interval_ms: 5_000,
            fail_timeout_ms: 5_000,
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

impl Config {
    pub fn single(url: String) -> Self {
        Self {
            targets: vec![url],
            ..Self::default()
        }
    }

    pub fn prepare(self, base: &Path) -> Result<Pool, String> {
        if !(1..=256).contains(&self.targets.len()) {
            return Err(
                "targets: expected 1..=256 origins, e.g. [\"http://127.0.0.1:9001\"]".into(),
            );
        }
        for (value, name) in [
            (self.health_interval_ms, "health_interval_ms"),
            (self.fail_timeout_ms, "fail_timeout_ms"),
            (self.connect_timeout_ms, "connect_timeout_ms"),
            (self.header_timeout_ms, "header_timeout_ms"),
            (self.idle_timeout_ms, "idle_timeout_ms"),
            (self.queue_timeout_ms, "queue_timeout_ms"),
            (self.retry_budget_ms, "retry_budget_ms"),
        ] {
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
        let health = self
            .health_path
            .as_ref()
            .map(|p| {
                p.parse::<PathAndQuery>()
                    .ok()
                    .filter(|u| p.starts_with('/') && u.as_str() == p)
                    .ok_or("health_path: expected an absolute path, e.g. /healthz")
            })
            .transpose()?;
        let mut targets = Vec::new();
        for (i, url) in self.targets.iter().enumerate() {
            let target = Target::parse(url, self.max_in_flight).ok_or_else(|| {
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
            targets.push(Arc::new(target));
        }
        if self.ca_file.is_some()
            && !targets
                .iter()
                .any(|t| t.origin.scheme_str() == Some("https"))
        {
            return Err("ca_file: requires an https:// target".into());
        }
        let clients = Clients::new(&self, base)?;
        Ok(Pool {
            clients,
            targets,
            health,
            cursor: AtomicUsize::new(0),
            queue: Semaphore::new(self.max_queue),
            available: Arc::new(Notify::new()),
            stop: CancellationToken::new(),
            config: self,
        })
    }
}

struct Target {
    origin: Uri,
    h2c: bool,
    slots: Arc<Semaphore>,
    started: Instant,
    retry_at: AtomicU64,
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
        Some(Self {
            origin,
            h2c,
            slots: Arc::new(Semaphore::new(slots)),
            started: Instant::now(),
            retry_at: AtomicU64::new(0),
        })
    }

    fn healthy(&self) -> bool {
        self.retry_at.load(Relaxed) <= self.started.elapsed().as_millis() as u64
    }

    fn failed(&self, config: &Config) {
        // With active probes only a successful probe can reinstate this target.
        let next = if config.health_path.is_some() {
            u64::MAX
        } else {
            self.started.elapsed().as_millis() as u64 + config.fail_timeout_ms
        };
        self.retry_at.store(next, Relaxed);
    }

    fn route(&self, req: &mut Request<Body>) {
        if !self.h2c && self.origin.scheme_str() == Some("http") && req.headers().contains_key(TE) {
            req.headers_mut()
                .insert(CONNECTION, HeaderValue::from_static("TE"));
        }
        let mut parts = self.origin.clone().into_parts();
        parts.path_and_query = req.uri().path_and_query().cloned();
        *req.uri_mut() = Uri::from_parts(parts).expect("validated origin and path");
        *req.version_mut() = if self.h2c {
            Version::HTTP_2
        } else {
            Version::HTTP_11
        };
    }
}

pub struct Pool {
    config: Config,
    clients: Clients,
    targets: Vec<Arc<Target>>,
    health: Option<PathAndQuery>,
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
    slot: Option<OwnedSemaphorePermit>,
    available: Arc<Notify>,
}

impl Drop for Lease {
    fn drop(&mut self) {
        drop(self.slot.take());
        self.available.notify_one();
    }
}

impl Pool {
    pub fn start(self: &Arc<Self>) {
        let Some(health) = &self.health else { return };
        let interval = Duration::from_millis(self.config.health_interval_ms);
        for target in &self.targets {
            let target = target.clone();
            let stop = self.stop.clone();
            let clients = self.clients.clone();
            let path = health.clone();
            tokio::spawn(async move {
                let probe = async {
                    loop {
                        let mut req = Request::new(empty());
                        *req.uri_mut() =
                            Uri::builder().path_and_query(path.clone()).build().unwrap();
                        target.route(&mut req);
                        let result = clients.request(req, target.h2c, false).await;
                        let ok = result.is_ok_and(|r| r.status().is_success());
                        target
                            .retry_at
                            .store(if ok { 0 } else { u64::MAX }, Relaxed);
                        sleep(interval).await;
                    }
                };
                tokio::select! {
                    _ = stop.cancelled() => {},
                    _ = probe => {},
                }
            });
        }
    }

    pub fn health(&self) -> impl Iterator<Item = bool> + '_ {
        self.targets.iter().map(|target| target.healthy())
    }

    pub fn healthy(&self) -> usize {
        self.targets.iter().filter(|t| t.healthy()).count()
    }

    fn select(&self) -> Option<(&Target, Lease)> {
        let count = self.targets.len();
        let first = self.cursor.fetch_add(1, Relaxed) % count;
        let targets = self.targets[first..]
            .iter()
            .chain(&self.targets[..first])
            .filter(|t| t.healthy());
        let acquire = |target: &Arc<Target>| {
            let slot = target.slots.clone().try_acquire_owned().ok()?;
            Some(Lease {
                slot: Some(slot),
                available: self.available.clone(),
            })
        };
        if matches!(self.config.balance, Balance::LeastConn) {
            let best = targets
                .clone()
                .min_by_key(|t| self.config.max_in_flight - t.slots.available_permits())?;
            if let Some(lease) = acquire(best) {
                return Some((best, lease));
            }
        }
        targets
            .into_iter()
            .find_map(|t| acquire(t).map(|lease| (t.as_ref(), lease)))
    }

    async fn acquire(&self) -> Option<(&Target, Lease)> {
        if let Some(result) = self.select() {
            return Some(result);
        }
        let _waiting = self.queue.try_acquire().ok()?;
        timeout(Duration::from_millis(self.config.queue_timeout_ms), async {
            loop {
                let ready = self.available.notified();
                tokio::pin!(ready);
                ready.as_mut().enable();
                if self.healthy() == 0 {
                    return None;
                }
                if let Some(result) = self.select() {
                    return Some(result);
                }
                ready.await;
            }
        })
        .await
        .ok()
        .flatten()
    }

    pub async fn send(&self, req: Request<Body>, peer: SocketAddr, tls: bool) -> Response<Body> {
        self.forward(req, peer, tls, false).await
    }

    pub fn send_auth(
        &self,
        req: Request<Body>,
        peer: SocketAddr,
        tls: bool,
    ) -> impl Future<Output = Response<Body>> {
        self.forward(req, peer, tls, true)
    }

    async fn forward(
        &self,
        mut req: Request<Body>,
        peer: SocketAddr,
        tls: bool,
        auth: bool,
    ) -> Response<Body> {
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
        req.extensions_mut().clear();
        forward_headers(&mut req, peer, tls, ws, auth);

        // Clone just the head, and only when a second empty request is possible.
        let retry = self.config.retries > 0
            && !ws
            && req.body().is_end_stream()
            && matches!(*req.method(), Method::GET | Method::HEAD | Method::OPTIONS);
        let deadline = Instant::now() + Duration::from_millis(self.config.retry_budget_ms);
        let (replay, mut request) = if retry {
            let (parts, body) = req.into_parts();
            let first = Request::from_parts(parts.clone(), body);
            (Some(parts), first)
        } else {
            (None, req)
        };
        for attempt in 0..=self.config.retries {
            let run = async {
                let Some((target, lease)) = self.acquire().await else {
                    return Err(503);
                };
                if target.h2c && ws {
                    return Err(400);
                }
                target.route(&mut request);
                let result = self.clients.request(request, target.h2c, ws).await;
                let passive_failure = match &result {
                    Err(code) => *code >= 500,
                    Ok(response) => response.status().is_server_error(),
                };
                if passive_failure {
                    target.failed(&self.config);
                }
                result.map(|response| (response, lease))
            };
            let result = if retry {
                timeout_at(deadline, run).await.unwrap_or(Err(504))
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
                            return reply(502, "invalid upstream upgrade");
                        };
                        let upstream = hyper::upgrade::on(&mut res);
                        transport::relay(downstream, upstream, lease, idle, lifetime);
                        strip_hop(res.headers_mut());
                        set_upgrade(res.headers_mut());
                        return res.map(|_| empty());
                    }
                    strip_hop(res.headers_mut());
                    return res.map(|body| StreamingBody::wrap(body, lease, idle));
                }
                Err(code) => {
                    if let Some(parts) = &replay
                        && attempt < self.config.retries
                        && matches!(code, 502 | 504)
                        && Instant::now() < deadline
                    {
                        request = Request::from_parts(parts.clone(), empty());
                        continue;
                    }
                    return reply(code, "upstream unavailable");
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

fn strip_hop(headers: &mut HeaderMap) {
    // RFC 9110 §7.6.1 requires handling every Connection field line.
    let nominated: Vec<_> = headers
        .get_all(CONNECTION)
        .iter()
        .flat_map(|v| v.as_bytes().split(|b| *b == b','))
        .filter_map(|field| HeaderName::from_bytes(field.trim_ascii()).ok())
        .collect();
    for name in nominated {
        headers.remove(name);
    }
    for name in [
        "connection",
        "keep-alive",
        "proxy-connection",
        "proxy-authentication-info",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "transfer-encoding",
        "upgrade",
        "http2-settings",
    ] {
        headers.remove(name);
    }
}

fn forward_headers(req: &mut Request<Body>, peer: SocketAddr, tls: bool, ws: bool, auth: bool) {
    let host = req
        .uri()
        .authority()
        .and_then(|h| HeaderValue::from_str(h.as_str()).ok())
        .or_else(|| req.headers().get(HOST).cloned());
    let headers = req.headers_mut();
    let trailers = has_token(headers, TE, "trailers");
    strip_hop(headers);
    // hyper supplies the target's authority. Never forward untrusted address hints.
    headers.remove(HOST);
    headers.retain(|k, _| {
        (auth && matches!(k.as_str(), "x-forwarded-uri" | "x-forwarded-method")
            || !k.as_str().starts_with("x-forwarded-"))
            && !matches!(
                k.as_str(),
                "x-real-ip" | "forwarded" | "true-client-ip" | "cf-connecting-ip"
            )
    });
    if let Some(host) = host {
        headers.insert("x-forwarded-host", host);
    }
    headers.insert("x-forwarded-for", peer.ip().to_string().parse().unwrap());
    headers.insert(
        "x-forwarded-proto",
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
        assert!(pool.acquire().await.is_none());
        drop(permit1);
        assert_eq!(pending.await.unwrap().0.origin, first.origin);
        drop((permit2, permit3, permit4));
    }
}
