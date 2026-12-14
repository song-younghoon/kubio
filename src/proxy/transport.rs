use std::{
    error::Error,
    future::Future,
    path::Path,
    pin::Pin,
    sync::Arc,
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
    time::{Sleep, sleep, timeout},
};
use tower_service::Service;

use super::{Config, Lease};
use crate::{Body, BoxError};

// Bound even speculative pool dials (including DNS and the TLS handshake).
#[derive(Clone)]
struct Connector(HttpsConnector<HttpConnector>, Duration);

impl Service<Uri> for Connector {
    type Response = <HttpsConnector<HttpConnector> as Service<Uri>>::Response;
    type Error = BoxError;
    type Future = Pin<Box<dyn Future<Output = Result<Self::Response, BoxError>> + Send>>;

    fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        self.0.poll_ready(cx)
    }

    fn call(&mut self, uri: Uri) -> Self::Future {
        let pending = timeout(self.1, self.0.call(uri));
        Box::pin(async move { pending.await? })
    }
}

#[derive(Clone)]
pub(super) struct Clients {
    normal: Client<Connector, Upload>,
    h2c: Option<Client<Connector, Upload>>,
    websocket: Client<Connector, Upload>,
    header_timeout: Duration,
}

impl Clients {
    pub(super) fn new(cfg: &Config, base: &Path) -> Result<Self, String> {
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
        // Keep the same ring provider as the inbound TLS implementation.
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
                .pool_idle_timeout(Duration::from_millis(cfg.idle_timeout_ms))
                .pool_max_idle_per_host(cfg.max_idle)
                .http1_max_buf_size(65_536)
                .http2_max_header_list_size(65_536)
                .http2_only(h2c)
                .retry_canceled_requests(false)
                .build(Connector(
                    transport,
                    Duration::from_millis(cfg.connect_timeout_ms),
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
        })
    }

    pub(super) async fn request(
        &self,
        request: Request<Body>,
        h2c: bool,
        ws: bool,
    ) -> Result<Response<Incoming>, u16> {
        let client = if h2c {
            self.h2c.as_ref().expect("configured h2c origin")
        } else if ws {
            &self.websocket
        } else {
            &self.normal
        };
        timeout(self.header_timeout, client.request(request.map(Upload)))
            .await
            .map_err(|_| 504u16)?
            .map_err(|error| {
                // Invalid uploads and downstream disconnects must not evict an origin.
                let mut source = error.source();
                while let Some(e) = source {
                    if e.downcast_ref::<hyper::Error>()
                        .is_some_and(hyper::Error::is_user)
                    {
                        return 400;
                    }
                    source = e.source();
                }
                502
            })
    }
}

fn filter_trailers(mut frame: Frame<Bytes>) -> Frame<Bytes> {
    if let Some(headers) = frame.trailers_mut() {
        super::strip_hop(headers);
        headers.retain(|name, _| {
            !name.as_str().starts_with("x-forwarded-")
                && !matches!(
                    name.as_str(),
                    "host"
                        | "content-length"
                        | "authorization"
                        | "cookie"
                        | "set-cookie"
                        | "trailer"
                        | "forwarded"
                        | "x-real-ip"
                        | "true-client-ip"
                        | "cf-connecting-ip"
                )
        });
    }
    frame
}

struct Upload(Body);

impl HttpBody for Upload {
    type Data = Bytes;
    type Error = BoxError;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, BoxError>>> {
        Pin::new(&mut self.0)
            .poll_frame(cx)
            .map(|frame| frame.map(|r| r.map(filter_trailers)))
    }
    fn is_end_stream(&self) -> bool {
        self.0.is_end_stream()
    }
    fn size_hint(&self) -> SizeHint {
        self.0.size_hint()
    }
}

pub(super) struct StreamingBody {
    body: Incoming,
    _lease: Lease,
    idle: Duration,
    timer: Option<Pin<Box<Sleep>>>,
}

impl StreamingBody {
    pub(super) fn wrap(body: Incoming, lease: Lease, idle: Duration) -> Body {
        Self {
            body,
            _lease: lease,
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
        match Pin::new(&mut self.body).poll_frame(cx) {
            Poll::Ready(frame) => {
                self.timer = None;
                Poll::Ready(frame.map(|result| result.map(filter_trailers).map_err(Into::into)))
            }
            Poll::Pending => {
                let idle = self.idle;
                let timer = self.timer.get_or_insert_with(|| Box::pin(sleep(idle)));
                if timer.as_mut().poll(cx).is_ready() {
                    Poll::Ready(Some(Err("upstream response idle timeout".into())))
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
    lifetime.tasks.clone().spawn(async move {
        let _lease = lease;
        let lifetime = lifetime;
        let retired = async {
            lifetime.retire.cancelled().await;
            sleep(lifetime.grace).await
        };
        tokio::pin!(retired);
        let handshake = timeout(idle, async { tokio::try_join!(downstream, upstream) });
        let upgrades = tokio::select! {
            pair = handshake => pair,
            _ = &mut retired => return,
        };
        let Ok(Ok((a, b))) = upgrades else { return };
        let (ar, aw) = split(TokioIo::new(a));
        let (br, bw) = split(TokioIo::new(b));
        let activity = Notify::new();
        let copies = async { tokio::try_join!(copy(ar, bw, &activity), copy(br, aw, &activity)) };
        let inactive = async { while timeout(idle, activity.notified()).await.is_ok() {} };
        tokio::select! {
            _ = copies => {},
            _ = inactive => {},
            _ = retired => {},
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
