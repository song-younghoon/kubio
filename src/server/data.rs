use super::*;
use crate::{config, full, reply, route};
use bytes::Bytes;
use http::{Method, Response, header::*, uri::Authority};
use hyper::body::{Body as HttpBody, Frame, SizeHint};
use std::{
    pin::Pin,
    sync::atomic::{AtomicBool, Ordering::Relaxed},
    task::{Context, Poll},
    time::Instant,
};
use tokio::time::Sleep;

#[derive(serde::Serialize)]
#[serde(untagged)]
pub(super) enum Log {
    Access {
        event: &'static str,
        request_id: u64,
        generation: u64,
        status: u16,
        elapsed_us: u64,
        bytes: u64,
        pool: Option<usize>,
        target: Option<usize>,
        retries: usize,
        failure: Option<&'static str>,
        outcome: &'static str,
    },
    Event(serde_json::Value),
    Certificate {
        #[serde(flatten)]
        value: serde_json::Value,
        #[serde(skip)]
        queued: Instant,
    },
    #[serde(skip)]
    Flush(tokio::sync::oneshot::Sender<()>),
}

struct Access {
    state: Arc<Session>,
    _permit: crate::lifetime::Permit,
    start: Instant,
    emit: bool,
    id: u64,
    generation: u64,
    bytes: u64,
    status: u16,
    trace: crate::proxy::Trace,
    done: bool,
    final_length: Option<u64>,
    error: Option<&'static str>,
    version: http::Version,
    grpc: bool,
    sse: bool,
}

impl Access {
    fn kinds(&self) -> impl Iterator<Item = &super::Drain> {
        let s = &self.state.stats;
        [
            match self.version {
                http::Version::HTTP_2 => Some(&s.h2),
                http::Version::HTTP_3 => Some(&s.h3),
                _ => None,
            },
            self.grpc.then_some(&s.grpc),
            self.sse.then_some(&s.sse),
        ]
        .into_iter()
        .flatten()
    }
}

impl Drop for Access {
    fn drop(&mut self) {
        let stats = &self.state.stats;
        let draining = self.state.deadline.get().is_some();
        let forced = !self.done && self.state.forced();
        let elapsed = self.start.elapsed().as_micros() as u64;
        let bucket = observe::BUCKETS.partition_point(|bound| *bound < elapsed);
        stats.duration[bucket].fetch_add(1, Relaxed);
        stats.elapsed.fetch_add(elapsed, Relaxed);
        let outcome = if self.done {
            if self.status == 101 {
                "upgrade"
            } else {
                "response"
            }
        } else if forced {
            "forced"
        } else if self.error == Some("retired") {
            stats.expired.fetch_add(1, Relaxed);
            "retired"
        } else if self.error.is_some() {
            stats.body_errors.fetch_add(1, Relaxed);
            "body_error"
        } else {
            stats.cancelled.fetch_add(1, Relaxed);
            "cancelled"
        };
        if self.error.is_some_and(|v| v.ends_with("timeout"))
            || (self.done
                && matches!(self.status, 408 | 503 | 504)
                && self
                    .trace
                    .failure
                    .is_some_and(|v| v.ends_with("timeout") || v == "upstream_retry_budget"))
        {
            stats.timeouts.fetch_add(1, Relaxed);
        }
        let bucket = if self.done {
            usize::from(self.status / 100)
        } else {
            0
        };
        stats.status[bucket].fetch_add(1, Relaxed);
        stats.bytes.fetch_add(self.bytes, Relaxed);
        stats.requests.end(draining, forced, self.done);
        for kind in self.kinds() {
            kind.active.fetch_sub(1, Relaxed);
            kind.end(draining, forced, self.done);
        }
        self.state.leave();
        if self.emit
            && self
                .state
                .log
                .try_send(Log::Access {
                    event: "access",
                    request_id: self.id,
                    generation: self.generation,
                    status: self.status,
                    elapsed_us: elapsed,
                    bytes: self.bytes,
                    pool: self.trace.pool,
                    target: self.trace.target,
                    retries: self.trace.retries,
                    failure: self.error.or(self.trace.failure),
                    outcome,
                })
                .is_err()
        {
            stats.dropped.fetch_add(1, Relaxed);
        }
    }
}

// The task-local follows the dispatch future across workers, even on drop.
struct Capture<'a>(&'a mut crate::proxy::Trace);
impl Drop for Capture<'_> {
    fn drop(&mut self) {
        let _ = TRACE.try_with(|trace| *self.0 = trace.get());
    }
}

// The boxed body pins its own idle clock. The origin body still owns
// its lease and separate pending-read timeout through the final frame.
pin_project_lite::pin_project! {
struct Stream {
    body: Body,
    idle: Duration,
    #[pin]
    deadline: Sleep,
    limit: Option<(usize, Arc<AtomicBool>)>,
    access: Option<Access>,
    retired: Option<Pin<Box<dyn Future<Output = ()> + Send>>>,
}
}

impl Stream {
    fn new(body: Body, limits: Limits) -> Self {
        let idle = Duration::from_secs(limits.body_idle_s);
        Self {
            body,
            idle,
            deadline: sleep(idle),
            limit: None,
            access: None,
            retired: None,
        }
    }
}

impl HttpBody for Stream {
    type Data = Bytes;
    type Error = BoxError;
    fn is_end_stream(&self) -> bool {
        self.body.is_end_stream()
    }
    fn size_hint(&self) -> SizeHint {
        self.body.size_hint()
    }
    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, BoxError>>> {
        let mut this = self.as_mut().project();
        let retired = this
            .retired
            .as_mut()
            .is_some_and(|f| f.as_mut().poll(cx).is_ready());
        if retired || this.deadline.as_mut().poll(cx).is_ready() {
            if let Some(log) = this.access {
                log.error = Some(if retired { "retired" } else { "stream_timeout" });
            }
            return Poll::Ready(Some(Err("stream deadline exceeded".into())));
        }
        let next = Pin::new(&mut *this.body).poll_frame(cx);
        if let Some(log) = this.access {
            match &next {
                Poll::Ready(None) => log.done = true,
                Poll::Ready(Some(Ok(frame))) => {
                    log.done = frame.is_trailers() || this.body.is_end_stream()
                }
                Poll::Ready(Some(Err(e))) => {
                    log.error = Some(
                        e.downcast_ref::<crate::proxy::BodyFailure>()
                            .map_or("response_error", |e| e.reason),
                    )
                }
                Poll::Pending => {}
            }
        }
        if let Poll::Ready(Some(Ok(frame))) = &next {
            this.deadline
                .reset(tokio::time::Instant::now() + *this.idle);
            if let Some(data) = frame.data_ref() {
                if let Some((left, too_large)) = this.limit {
                    if *left < data.len() {
                        too_large.store(true, Relaxed);
                        return Poll::Ready(Some(Err("body too large".into())));
                    }
                    *left -= data.len();
                }
                if let Some(log) = this.access {
                    log.bytes += data.len() as u64;
                    // Hyper H1 may stop polling after writing Content-Length.
                    log.done |= log.final_length == Some(log.bytes);
                }
            }
        }
        next
    }
}

fn host(req: &Request<Body>) -> Option<String> {
    let mut headers = req.headers().get_all(HOST).iter();
    let name = headers
        .next()
        .map(|h| h.to_str().ok()?.parse::<Authority>().ok());
    if headers.next().is_some() {
        return None;
    }
    let header = match name {
        Some(h) => Some(h?),
        None => None,
    };
    if req.version() == http::Version::HTTP_11 && header.is_none() {
        return None;
    }
    let authority = match (header.as_ref(), req.uri().authority()) {
        (Some(a), Some(b)) if a != b => return None,
        (Some(a), _) | (_, Some(a)) => a,
        _ => return None,
    };
    if authority.as_str().contains('@')
        || (authority.as_str().len() > authority.host().len() && authority.port().is_none())
    {
        return None;
    }
    let host = authority.host().trim_matches(['[', ']']);
    let host = host.strip_suffix('.').unwrap_or(host);
    config::domain(host).then(|| host.to_ascii_lowercase())
}

impl Generation {
    fn resolve<'a>(
        &'a self,
        req: &Request<Body>,
    ) -> Result<(std::borrow::Cow<'a, str>, &'a config::Site), u16> {
        // An absolute URI must still be compared with Host. Never accept
        // duplicate fields, even when the first names an exact site.
        if req.uri().authority().is_none() {
            let mut hosts = req.headers().get_all(HOST).iter();
            if let Some(value) = hosts.next() {
                if hosts.next().is_some() {
                    return Err(400);
                }
                if let Some((name, site)) = self
                    .config
                    .canonical_site(value.to_str().map_err(|_| 400u16)?)
                {
                    return Ok((name.into(), site));
                }
            }
        } else if matches!(req.version(), http::Version::HTTP_2 | http::Version::HTTP_3)
            && !req.headers().contains_key(HOST)
            && let Some(authority) = req.uri().authority()
            && let Some((name, site)) = self.config.canonical_site(authority.as_str())
        {
            // Only an exact configured authority is canonical. Conflicts, ports,
            // userinfo, case folding and wildcard matching stay on the validator.
            return Ok((name.into(), site));
        }
        let name = host(req).ok_or(400u16)?;
        let site = self.config.site(&name).ok_or(404u16)?;
        Ok((name.into(), site))
    }

    async fn dispatch(
        &self,
        req: Request<Body>,
        peer: SocketAddr,
        sni: Option<&str>,
    ) -> Response<Body> {
        let (name, site) = match self.resolve(&req) {
            Ok(pair) => pair,
            Err(status) => return reply(status, ""),
        };
        if req.method() == Method::CONNECT {
            return reply(405, "");
        }
        if let Some(sni) = sni {
            if sni != name || !site.tls {
                return reply(421, "");
            }
        } else if site.tls {
            if let Some(body) = self
                .tls
                .as_ref()
                .and_then(|t| t.challenge(&name, req.uri().path()))
            {
                return reply(200, body);
            }
            if !site.exceptions.iter().any(|p| p == req.uri().path()) {
                let port = self.config.https.unwrap().port();
                let suffix = if port == 443 {
                    String::new()
                } else {
                    format!(":{port}")
                };
                let target = req.uri().path_and_query().map_or("/", |p| p.as_str());
                let Ok(value) = HeaderValue::try_from(format!("https://{name}{suffix}{target}"))
                else {
                    return reply(400, "");
                };
                let mut res = reply(308, "");
                res.headers_mut().insert(LOCATION, value);
                return res;
            }
        }
        route::dispatch(site, req, peer, sni.is_some()).await
    }
}

impl Session {
    pub(crate) async fn process(
        self: Arc<Self>,
        mut req: Request<Body>,
        peer: SocketAddr,
        sni: Option<&str>,
    ) -> Response<Body> {
        let generation = self.live.load_full();
        let Some(permit) = self
            .deadline
            .get()
            .is_none()
            .then(|| self.requests.try_acquire())
            .flatten()
        else {
            self.stats.rejected.fetch_add(1, Relaxed);
            return reply(503, "");
        };
        let id = self.stats.sequence.fetch_add(1, Relaxed) + 1;
        let limits = self.limits;
        self.enter();
        let mut log = Access {
            state: self,
            _permit: permit,
            start: Instant::now(),
            emit: generation.config.access_log,
            generation: generation.id,
            trace: Default::default(),
            done: false,
            final_length: None,
            error: None,
            version: req.version(),
            sse: false,
            grpc: req
                .headers()
                .get(CONTENT_TYPE)
                .is_some_and(|v| v.as_bytes().starts_with(b"application/grpc")),
            id,
            bytes: 0,
            status: 0,
        };
        for kind in log.kinds() {
            kind.active.fetch_add(1, Relaxed);
        }
        let head = req.method() == Method::HEAD;
        let limit = limits.body_bytes;
        let mut exceeded = None;
        let large = req.body().size_hint().lower() > limit as u64
            || req
                .headers()
                .get(CONTENT_LENGTH)
                .and_then(|v| v.to_str().ok()?.parse::<u64>().ok())
                .is_some_and(|n| n > limit as u64);
        if !req.body().is_end_stream() && !large {
            let flag = Arc::new(AtomicBool::new(false));
            req = req.map(|body| {
                let mut stream = Stream::new(body, limits);
                stream.limit = Some((limit, flag.clone()));
                stream.boxed_unsync()
            });
            exceeded = Some(flag);
        }
        let token = generation.retired.clone();
        let grace = Duration::from_secs(limits.grace_s);
        if req.headers().contains_key(UPGRADE) {
            req.extensions_mut().insert(crate::TunnelLifetime {
                tracker: TunnelTracker(log.state.clone()),
                tasks: log.state.tasks.clone(),
                retire: token.clone(),
                grace,
            });
        }
        let mut retired = Box::pin(async move {
            token.expire(grace).await;
        });
        let mut res = if large {
            reply(413, "")
        } else {
            let capture = Capture(&mut log.trace);
            let dispatch = TRACE.scope(std::cell::Cell::default(), async {
                let _capture = capture;
                generation.dispatch(req, peer, sni).await
            });
            tokio::select! {
                res=dispatch=>res,
                _=&mut retired=>{log.error=Some("retired");reply(504,"")}
            }
        };
        if res.status().as_u16() >= 600 {
            res = reply(502, "invalid upstream status");
        }
        if exceeded.is_some_and(|f| f.load(Relaxed)) {
            res = reply(413, "")
        }
        if head || matches!(res.status().as_u16(), 204 | 205 | 304) {
            *res.body_mut() = full("");
            if matches!(res.status().as_u16(), 204 | 304) {
                res.headers_mut().remove(CONTENT_LENGTH);
            }
        }
        if let Some(value) = generation.alt_svc.as_ref().filter(|_| sni.is_some()) {
            res.headers_mut().insert(ALT_SVC, value.clone());
        } else {
            res.headers_mut().remove(ALT_SVC);
        }
        log.status = res.status().as_u16();
        if res
            .headers()
            .get(CONTENT_TYPE)
            .is_some_and(|v| v.as_bytes().starts_with(b"text/event-stream"))
        {
            log.sse = true;
            log.state.stats.sse.active.fetch_add(1, Relaxed);
        }
        if generation.config.access_log {
            res.headers_mut()
                .insert("x-request-id", HeaderValue::from(id));
        }
        if matches!(log.version, http::Version::HTTP_11 | http::Version::HTTP_10)
            && res.body().size_hint().exact().is_none()
        {
            log.final_length = res
                .headers()
                .get(CONTENT_LENGTH)
                .and_then(|v| v.to_str().ok()?.parse().ok());
        }
        if !res.body().is_end_stream() && log.final_length != Some(0) {
            return res.map(|body| {
                let mut stream = Stream::new(body, limits);
                stream.access = Some(log);
                stream.retired = Some(retired);
                stream.boxed_unsync()
            });
        }
        log.done = log.error.is_none();
        res
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn canonical_resolution_obeys_host_and_uri_rules() {
        let path = std::env::temp_dir().join(format!("kubio-site-{}", std::process::id()));
        std::fs::create_dir(&path).unwrap();
        let file = path.join("site.toml");
        std::fs::write(
            &file,
            r#"
            [[site]]
            host = "example.test"
            tls = "off"
            [[site.route]]
            respond = { status = 200 }
            [[site]]
            host = "*.example.test"
            tls = "off"
            [[site.route]]
            respond = { status = 201 }
        "#,
        )
        .unwrap();
        let config = config::load(&file);
        std::fs::remove_file(file).unwrap();
        std::fs::remove_dir(path).unwrap();
        let generation = Generation::prepare(config.unwrap()).await.unwrap();
        for version in [http::Version::HTTP_2, http::Version::HTTP_3] {
            let mut req = Request::builder()
                .uri("https://example.test/")
                .version(version)
                .body(full(""))
                .unwrap();
            assert!(matches!(
                generation.resolve(&req).unwrap().0,
                std::borrow::Cow::Borrowed("example.test")
            ));
            req.headers_mut()
                .insert(HOST, "other.test".parse().unwrap());
            assert_eq!(generation.resolve(&req).err(), Some(400));
            req.headers_mut().clear();
            *req.uri_mut() = "https://USER@example.test/".parse().unwrap();
            assert_eq!(generation.resolve(&req).err(), Some(400));
            *req.uri_mut() = "https://EXAMPLE.TEST.:443/".parse().unwrap();
            assert_eq!(generation.resolve(&req).unwrap().0, "example.test");
        }
        for (uri, fields, expected) in [
            ("/", vec!["example.test"], 200),
            ("/", vec!["EXAMPLE.TEST.:80"], 200),
            ("/", vec!["www.example.test"], 200),
            ("/", vec!["*.example.test"], 400),
            ("/", vec!["example.test", "example.test"], 400),
            ("/", vec!["user@example.test"], 400),
            ("/", vec!["example.test:bad"], 400),
            ("/", vec![], 400),
            ("http://example.test/", vec![], 400),
            ("http://other.test/", vec!["example.test"], 400),
            ("/", vec!["unknown.test"], 404),
        ] {
            let mut builder = Request::builder().uri(uri);
            for field in fields {
                builder = builder.header(HOST, field);
            }
            let req = builder.body(full("")).unwrap();
            assert_eq!(
                generation.resolve(&req).map_or_else(|code| code, |_| 200),
                expected
            );
        }
    }
}
