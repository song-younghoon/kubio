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
use tokio::{sync::OwnedSemaphorePermit, time::Sleep};

#[derive(serde::Serialize)]
pub(super) struct Log {
    request_id: u64,
    status: u16,
    elapsed_us: u128,
    bytes: u64,
}

struct Access {
    state: Arc<State>,
    _permit: OwnedSemaphorePermit,
    start: Instant,
    id: u64,
    bytes: u64,
    status: u16,
    enabled: bool,
}

impl Drop for Access {
    fn drop(&mut self) {
        let stats = &self.state.stats;
        if self.status == 0 {
            stats.status[0].fetch_add(1, Relaxed);
        }
        stats.bytes.fetch_add(self.bytes, Relaxed);
        if self.enabled
            && self
                .state
                .log
                .try_send(Log {
                    request_id: self.id,
                    status: self.status,
                    elapsed_us: self.start.elapsed().as_micros(),
                    bytes: self.bytes,
                })
                .is_err()
        {
            stats.dropped.fetch_add(1, Relaxed);
        }
    }
}

struct Stream {
    body: Body,
    idle: Duration,
    deadline: Pin<Box<Sleep>>,
    limit: Option<(usize, Arc<AtomicBool>)>,
    access: Option<Access>,
    retired: Option<Pin<Box<dyn Future<Output = ()> + Send>>>,
}

impl Stream {
    fn new(body: Body, limits: Limits) -> Self {
        let idle = Duration::from_secs(limits.body_idle_s);
        Self {
            body,
            idle,
            deadline: Box::pin(sleep(idle)),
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
        if self.deadline.as_mut().poll(cx).is_ready()
            || self
                .retired
                .as_mut()
                .is_some_and(|f| f.as_mut().poll(cx).is_ready())
        {
            return Poll::Ready(Some(Err("stream deadline exceeded".into())));
        }
        let next = Pin::new(&mut self.body).poll_frame(cx);
        if let Poll::Ready(Some(Ok(frame))) = &next {
            let idle = self.idle;
            self.deadline
                .as_mut()
                .reset(tokio::time::Instant::now() + idle);
            if let Some(data) = frame.data_ref() {
                if let Some((left, too_large)) = &mut self.limit {
                    if *left < data.len() {
                        too_large.store(true, Relaxed);
                        return Poll::Ready(Some(Err("body too large".into())));
                    }
                    *left -= data.len();
                }
                if let Some(log) = &mut self.access {
                    log.bytes += data.len() as u64;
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
    async fn dispatch(
        &self,
        req: Request<Body>,
        peer: SocketAddr,
        sni: Option<&str>,
    ) -> Response<Body> {
        let Some(name) = host(&req) else {
            return reply(400, "");
        };
        let Some(site) = self.config.site(&name) else {
            return reply(404, "");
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

impl State {
    pub(crate) async fn process(
        self: Arc<Self>,
        mut req: Request<Body>,
        peer: SocketAddr,
        sni: Option<&str>,
    ) -> Response<Body> {
        let generation = self.live.load_full();
        let Ok(permit) = self.requests.clone().try_acquire_owned() else {
            self.stats.rejected.fetch_add(1, Relaxed);
            return reply(503, "");
        };
        let id = self.stats.sequence.fetch_add(1, Relaxed) + 1;
        let mut log = Access {
            state: self.clone(),
            _permit: permit,
            start: Instant::now(),
            id,
            bytes: 0,
            status: 0,
            enabled: generation.config.access_log,
        };
        let head = req.method() == Method::HEAD;
        let limit = self.limits.body_bytes;
        let mut exceeded = None;
        let large = req.body().size_hint().lower() > limit as u64
            || req
                .headers()
                .get(CONTENT_LENGTH)
                .and_then(|v| v.to_str().ok()?.parse::<u64>().ok())
                .is_some_and(|n| n > limit as u64);
        if !req.body().is_end_stream() && !large {
            let mut stream = Stream::new(std::mem::replace(req.body_mut(), full("")), self.limits);
            let flag = Arc::new(AtomicBool::new(false));
            stream.limit = Some((limit, flag.clone()));
            exceeded = Some(flag);
            *req.body_mut() = stream.boxed_unsync();
        }
        let token = generation.retired.clone();
        let grace = Duration::from_secs(self.limits.grace_s);
        if req.headers().contains_key(UPGRADE) {
            req.extensions_mut().insert(crate::TunnelLifetime {
                tasks: self.tasks.clone(),
                retire: token.clone(),
                grace,
            });
        }
        let mut retired = Box::pin(async move {
            token.cancelled().await;
            sleep(grace).await;
        });
        let mut res = if large {
            reply(413, "")
        } else {
            tokio::select! {
                res=generation.dispatch(req,peer,sni)=>res,
                _=&mut retired=>reply(504,"")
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
        if sni.is_some() && generation.config.http3 {
            let port = generation.config.https.unwrap().port();
            res.headers_mut().insert(
                ALT_SVC,
                HeaderValue::try_from(format!("h3=\":{port}\"; ma=300")).unwrap(),
            );
        } else {
            res.headers_mut().remove(ALT_SVC);
        }
        log.status = res.status().as_u16();
        self.stats.status[(log.status / 100) as usize].fetch_add(1, Relaxed);
        if generation.config.access_log {
            res.headers_mut()
                .insert("x-request-id", HeaderValue::from(id));
        }
        if !res.body().is_end_stream() {
            let mut stream = Stream::new(std::mem::replace(res.body_mut(), full("")), self.limits);
            stream.access = Some(log);
            stream.retired = Some(retired);
            *res.body_mut() = stream.boxed_unsync();
        }
        res
    }
}
