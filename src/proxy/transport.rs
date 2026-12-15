use std::{
    error::Error,
    future::Future,
    path::Path,
    pin::Pin,
    sync::{
        Arc, OnceLock,
        atomic::{AtomicU8, Ordering::Relaxed},
    },
    task::{Context, Poll},
    time::Duration,
};

use bytes::Bytes;
use http::{Request, Response, Uri};
use http_body_util::BodyExt;
use hyper::{
    body::{Body as HttpBody, Frame, Incoming, SizeHint},
    upgrade::OnUpgrade,
};
use hyper_rustls::{HttpsConnector, HttpsConnectorBuilder};
use hyper_util::{
    client::legacy::{Client, connect::HttpConnector},
    rt::{TokioExecutor, TokioIo, TokioTimer},
};
use rustls::{
    ClientConfig, RootCertStore,
    pki_types::{CertificateDer, pem::PemObject},
};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, split},
    sync::Notify,
    time::{Instant, Sleep, sleep, timeout, timeout_at},
};
use tower_service::Service;

use super::{BodyFailure, Config, Counters, Failure, Lease, Observer, wire::Wire};
use crate::{Body, BoxError};

// Hyper races a pooled checkout with a lazy dial. When checkout wins it
// spawns a started dial to finish in the background. A task-local scope follows
// the foreground future across worker changes, but is not inherited by spawn.
tokio::task_local! {
    static CHECKOUT: ();
}

// Give an in-flight return one scheduling turn before polling the socket.
// Never cancel an already-started network operation or replay a request.
async fn still_needed() -> bool {
    tokio::task::yield_now().await;
    CHECKOUT.try_with(|_| ()).is_ok()
}

// Bound even speculative pool dials (including DNS and the TLS handshake).
#[derive(Clone)]
struct Connector(
    HttpsConnector<HttpConnector>,
    Duration,
    Arc<OnceLock<Observer>>,
);

impl Service<Uri> for Connector {
    type Response = super::wire::Wire;
    type Error = BoxError;
    type Future = Pin<Box<dyn Future<Output = Result<Self::Response, BoxError>> + Send>>;

    fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        self.0.poll_ready(cx)
    }

    fn call(&mut self, uri: Uri) -> Self::Future {
        let defer = CHECKOUT.try_with(|_| ()).is_ok();
        let pending = self.0.call(uri);
        let counters = self.2.get().expect("observed pool").counters.clone();
        let bounded = timeout(self.1, async move {
            if defer && !still_needed().await {
                // Only the detached connector sees this result.
                counters.upstream_dial_skipped_total.fetch_add(1, Relaxed);
                return Err(BoxError::from(std::io::Error::from(
                    std::io::ErrorKind::Interrupted,
                )));
            }
            pending.await.map(|stream| Wire::new(stream, counters))
        });
        Box::pin(async move { bounded.await? })
    }
}

#[derive(Clone)]
pub(super) struct Clients {
    normal: Client<Connector, Upload>,
    h2c: Option<Client<Connector, Upload>>,
    websocket: Client<Connector, Upload>,
    header_timeout: Duration,
    pooled: bool,
}

impl Clients {
    pub(super) fn new(
        cfg: &Config,
        base: &Path,
        observer: Arc<OnceLock<Observer>>,
    ) -> Result<Self, String> {
        let mut roots = RootCertStore::empty();
        if let Some(path) = &cfg.ca_file {
            let error = "ca_file: expected a readable PEM CA bundle, e.g. ./ca.pem";
            for cert in CertificateDer::pem_file_iter(base.join(path)).map_err(|_| error)? {
                roots.add(cert.map_err(|_| error)?).map_err(|_| error)?;
            }
            if roots.is_empty() {
                return Err(error.into());
            }
        } else {
            roots.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
        }
        // Use the original ring client policy, independent of inbound groups.
        #[allow(deprecated)]
        let tls =
            ClientConfig::builder_with_provider(Arc::new(rustls::crypto::ring::default_provider()))
                .with_safe_default_protocol_versions()
                .map_err(|_| "upstream TLS protocol mismatch")?
                .with_root_certificates(roots)
                .with_no_client_auth();
        let build = |h2c: bool, force_http1: bool| {
            let mut tcp = HttpConnector::new();
            tcp.enforce_http(false);
            tcp.set_nodelay(true);
            let builder = HttpsConnectorBuilder::new()
                .with_tls_config(tls.clone())
                .https_or_http()
                .enable_http1();
            let transport = if force_http1 {
                builder.wrap_connector(tcp)
            } else {
                builder.enable_http2().wrap_connector(tcp)
            };
            Client::builder(TokioExecutor::new())
                .pool_timer(TokioTimer::new())
                // Target::route supplies Host for every plaintext H1 exchange,
                // including health checks and upgrades. Mixed pools retain ALPN handling.
                .set_host(!cfg.targets.iter().all(|t| t.starts_with("http://")))
                .pool_idle_timeout(Duration::from_millis(cfg.idle_timeout_ms))
                .pool_max_idle_per_host(cfg.max_idle)
                .http1_max_buf_size(65_536)
                .http2_max_header_list_size(65_536)
                .http2_only(h2c)
                .retry_canceled_requests(false)
                .build(Connector(
                    transport,
                    Duration::from_millis(cfg.connect_timeout_ms),
                    observer.clone(),
                ))
        };
        Ok(Self {
            normal: build(false, false),
            h2c: cfg
                .targets
                .iter()
                .any(|s| s.starts_with("h2c://"))
                .then(|| build(true, false)),
            websocket: build(false, true),
            header_timeout: Duration::from_millis(cfg.header_timeout_ms),
            pooled: cfg.max_idle != 0,
        })
    }

    pub(super) async fn request(
        &self,
        request: Request<Body>,
        h2c: bool,
        ws: bool,
        probe_deadline: Option<Instant>,
    ) -> Result<Response<Incoming>, Failure> {
        let client = if h2c {
            self.h2c.as_ref().expect("configured h2c origin")
        } else if ws {
            &self.websocket
        } else {
            &self.normal
        };
        let pooled_http = self.pooled && !ws && !h2c && request.uri().scheme_str() == Some("http");
        // The existing header deadline includes uploads. An unfinished
        // downstream body must not evict an otherwise healthy origin.
        let upload = (!request.body().is_end_stream()).then(|| Arc::new(AtomicU8::new(PENDING)));
        let pending = client.request(request.map(|body| Upload(body, upload.clone())));
        // A configured probe has a single absolute deadline including
        // checkout and connect. The connector's own upper bound still applies.
        let response = match probe_deadline {
            Some(deadline) => timeout_at(deadline, pending),
            None => timeout(self.header_timeout, pending),
        };
        let result = if pooled_http {
            CHECKOUT.scope((), response).await
        } else {
            response.await
        };
        let mut response = match result {
            Ok(Ok(response)) => response,
            Ok(Err(error)) => {
                if upload.as_ref().is_some_and(|s| s.load(Relaxed) == FAILED) {
                    return Err(Failure::Upload);
                }
                let mut source = error.source();
                while let Some(e) = source {
                    if e.downcast_ref::<hyper::Error>()
                        .is_some_and(hyper::Error::is_user)
                    {
                        return Err(Failure::Upload);
                    }
                    if error.is_connect()
                        && e.downcast_ref::<std::io::Error>()
                            .is_some_and(|e| e.kind() == std::io::ErrorKind::ConnectionRefused)
                    {
                        return Err(Failure::Refused);
                    }
                    source = e.source();
                }
                return Err(if error.is_connect() {
                    Failure::Connect
                } else {
                    Failure::Transport
                });
            }
            Err(_) => {
                return Err(if upload.is_some_and(|s| s.load(Relaxed) != COMPLETE) {
                    Failure::UploadTimeout
                } else {
                    Failure::HeaderTimeout
                });
            }
        };
        Wire::received(response.extensions_mut());
        if let Some(end) = probe_deadline {
            check_probe_deadline(end, Instant::now())?;
        }
        Ok(response)
    }
}

// Tokio polls the inner future first. Count received headers on the wire,
// but reject a probe if the timer was also ready in the same scheduler turn.
fn check_probe_deadline(end: Instant, received: Instant) -> Result<(), Failure> {
    if received >= end {
        Err(Failure::HeaderTimeout)
    } else {
        Ok(())
    }
}

fn filter_trailers(mut frame: Frame<Bytes>) -> Frame<Bytes> {
    if let Some(headers) = frame.trailers_mut() {
        super::Fields::Trailers.filter(headers);
    }
    frame
}

const PENDING: u8 = 0;
const COMPLETE: u8 = 1;
const FAILED: u8 = 2;

struct Upload(Body, Option<Arc<AtomicU8>>);

impl HttpBody for Upload {
    type Data = Bytes;
    type Error = BoxError;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, BoxError>>> {
        let result = Pin::new(&mut self.0).poll_frame(cx);
        if let Some(state) = &self.1
            && let Poll::Ready(frame) = &result
        {
            if matches!(frame, Some(Err(_))) {
                state.store(FAILED, Relaxed);
            } else if frame.is_none() || self.0.is_end_stream() {
                state.store(COMPLETE, Relaxed);
            }
        }
        result.map(|frame| frame.map(|r| r.map(filter_trailers)))
    }
    fn is_end_stream(&self) -> bool {
        self.0.is_end_stream()
    }
    fn size_hint(&self) -> SizeHint {
        self.0.size_hint()
    }
}

pin_project_lite::pin_project! {
pub(super) struct StreamingBody {
    body: Incoming,
    _lease: Lease,
    counters: Arc<Counters>,
    failed: bool,
    idle: Duration,
    #[pin]
    timer: Option<Sleep>,
}
}

impl StreamingBody {
    pub(super) fn wrap(
        body: Incoming,
        lease: Lease,
        idle: Duration,
        counters: Arc<Counters>,
    ) -> Body {
        Self {
            body,
            _lease: lease,
            counters,
            failed: false,
            idle,
            timer: None,
        }
        .boxed_unsync()
    }
}

impl HttpBody for StreamingBody {
    type Data = Bytes;
    type Error = BoxError;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, BoxError>>> {
        let mut this = self.as_mut().project();
        if *this.failed {
            return Poll::Ready(None);
        }
        match Pin::new(this.body).poll_frame(cx) {
            Poll::Ready(Some(Err(_))) => {
                *this.failed = true;
                this.timer.set(None);
                this.counters
                    .upstream_body_error_total
                    .fetch_add(1, Relaxed);
                Poll::Ready(Some(Err(Box::new(BodyFailure {
                    reason: "upstream_body_error",
                }))))
            }
            Poll::Ready(frame) => {
                this.timer.set(None);
                Poll::Ready(frame.map(|result| result.map(filter_trailers).map_err(Into::into)))
            }
            Poll::Pending => {
                // Start on the first pending read, never while the downstream is idle.
                if this.timer.is_none() {
                    this.timer.set(Some(sleep(*this.idle)));
                }
                if this
                    .timer
                    .as_pin_mut()
                    .is_some_and(|t| t.poll(cx).is_ready())
                {
                    *this.failed = true;
                    this.counters
                        .upstream_body_timeout_total
                        .fetch_add(1, Relaxed);
                    Poll::Ready(Some(Err(Box::new(BodyFailure {
                        reason: "upstream_body_timeout",
                    }))))
                } else {
                    Poll::Pending
                }
            }
        }
    }

    fn is_end_stream(&self) -> bool {
        self.body.is_end_stream()
    }
    fn size_hint(&self) -> SizeHint {
        self.body.size_hint()
    }
}

pub(super) fn relay(
    downstream: OnUpgrade,
    upstream: OnUpgrade,
    lease: Lease,
    idle: Duration,
    lifetime: crate::TunnelLifetime,
) {
    let mut guard: crate::server::TunnelGuard = lifetime.tracker.open();
    lifetime.tasks.clone().spawn(async move {
        let _lease = lease;
        let lifetime = lifetime;
        let retired = lifetime.retire.expire(lifetime.grace);
        tokio::pin!(retired);
        let handshake = timeout(idle, async { tokio::try_join!(downstream, upstream) });
        let upgrades = tokio::select! {
            biased;
            _ = &mut retired => { guard.force(); return; },
            pair = handshake => pair,
        };
        let (a, b) = match upgrades {
            Ok(Ok(upgrades)) => upgrades,
            Ok(Err(_)) => return,
            Err(_) => {
                guard.timeout();
                return;
            }
        };
        let (ar, aw) = split(TokioIo::new(a));
        let (br, bw) = split(TokioIo::new(b));
        let activity = Notify::new();
        let copies = async { tokio::try_join!(copy(ar, bw, &activity), copy(br, aw, &activity)) };
        let inactive = async { while timeout(idle, activity.notified()).await.is_ok() {} };
        tokio::select! {
            biased;
            _ = retired => guard.force(),
            _ = inactive => guard.timeout(),
            _ = copies => {},
        }
    });
}

async fn copy(
    mut from: impl AsyncRead + Unpin,
    mut to: impl AsyncWrite + Unpin,
    activity: &Notify,
) -> std::io::Result<()> {
    let mut buf = [0; 8192];
    loop {
        let n = from.read(&mut buf).await?;
        if n == 0 {
            return to.shutdown().await;
        }
        to.write_all(&buf[..n]).await?;
        activity.notify_one();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn probe_header_boundary_is_exclusive() {
        let end = Instant::now();
        let tick = Duration::from_nanos(1);
        assert!(check_probe_deadline(end, end - tick).is_ok());
        for received in [end, end + tick] {
            assert!(matches!(
                check_probe_deadline(end, received),
                Err(Failure::HeaderTimeout)
            ));
        }
    }

    #[tokio::test]
    async fn foreground_keeps_checkout_scope_but_detached_dial_loses_it() {
        CHECKOUT
            .scope((), async {
                assert!(still_needed().await);
                let mut dial = Box::pin(still_needed());
                std::future::poll_fn(|cx| {
                    assert!(dial.as_mut().poll(cx).is_pending());
                    Poll::Ready(())
                })
                .await;
                assert!(!tokio::spawn(dial).await.unwrap());
                assert!(still_needed().await);
            })
            .await;
        assert!(CHECKOUT.try_with(|_| ()).is_err());
    }
}
