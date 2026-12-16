mod admin;
mod data;
mod observe;
use observe::{Drain, Generations};
pub(crate) use observe::{Session, TunnelGuard, TunnelTracker, certificate_event, health_log};
tokio::task_local! { pub(crate) static TRACE: std::cell::Cell<crate::proxy::Trace>; }

use crate::{
    Body, BoxError,
    config::{Config, Limits},
    tls,
};
pub use admin::{command, request, run};
use arc_swap::ArcSwap;
use http::Request;
use http_body_util::BodyExt;
use hyper::{
    body::Incoming,
    server::conn::{http1, http2},
    service::service_fn,
};
use hyper_util::rt::{TokioIo, TokioTimer};
use std::{
    convert::Infallible,
    net::SocketAddr,
    sync::{Arc, atomic::AtomicU64},
    time::Duration,
};
use tokio::{
    io::{AsyncRead, AsyncWrite, AsyncWriteExt},
    net::TcpListener,
    sync::{Semaphore, mpsc},
    time::{sleep, timeout},
};
use tokio_rustls::TlsAcceptor;
use tokio_util::{sync::CancellationToken, task::TaskTracker};

pub(crate) struct Generation {
    id: u64,
    pub config: Config,
    pub tls: Option<Arc<tls::Service>>,
    retired: Arc<crate::lifetime::Retirement>,
    alt_svc: Option<http::HeaderValue>,
}

impl Generation {
    async fn prepare(mut config: Config) -> Result<Self, String> {
        let tls = match config.plan.take() {
            Some(p) => Some(p.activate().await?),
            None => None,
        };
        let alt_svc = config.http3.then(|| {
            let port = config.https.expect("validated HTTPS listener").port();
            http::HeaderValue::try_from(format!(r#"h3=":{port}"; ma=300"#)).unwrap()
        });
        Ok(Self {
            id: 1,
            config,
            tls,
            alt_svc,
            retired: Arc::default(),
        })
    }

    fn start(&self, counters: &Arc<crate::proxy::Counters>) {
        if let Some(t) = &self.tls {
            t.start();
        }
        for (i, pool) in self.config.pools.iter().enumerate() {
            pool.start(i, self.id, counters.clone())
        }
    }

    fn retire(&self) {
        self.retired.cancel();
        if let Some(t) = &self.tls {
            t.retire()
        }
        for pool in &self.config.pools {
            pool.stop()
        }
    }
}

#[derive(Default)]
struct Metrics {
    sequence: AtomicU64,
    bytes: AtomicU64,
    dropped: AtomicU64,
    reloaded: AtomicU64,
    failed: AtomicU64,
    rejected: AtomicU64,
    status: [AtomicU64; 6],
    duration: [AtomicU64; 8],
    elapsed: AtomicU64,
    last_reload: AtomicU64,
    busy: AtomicU64,
    cancelled: AtomicU64,
    timeouts: AtomicU64,
    body_errors: AtomicU64,
    h2: Drain,
    h3: Drain,
    grpc: Drain,
    sse: Drain,
    ws: Drain,
    requests: Drain,
    ws_timeouts: AtomicU64,
    expired: AtomicU64,
    refused: AtomicU64,
}

pub(crate) struct State {
    live: ArcSwap<Generation>,
    certificates: Arc<tls::Monitor>,
    pub limits: Limits,
    pub connections: Arc<Semaphore>,
    requests: Arc<crate::lifetime::Slots>,
    pub shutdown: CancellationToken,
    pub tasks: TaskTracker,
    force: CancellationToken,
    generations: std::sync::Mutex<Generations>,
    deadline: std::sync::OnceLock<tokio::time::Instant>,
    counters: Arc<crate::proxy::Counters>,
    stats: Metrics,
    log: mpsc::Sender<data::Log>,
}

// Keep admission tied to the socket, including after hyper transfers it to WebSocket.
struct Admitted {
    socket: tokio::net::TcpStream,
    _slot: tokio::sync::OwnedSemaphorePermit,
}

use std::{
    io,
    pin::Pin,
    task::{Context, Poll},
};

impl AsyncRead for Admitted {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut tokio::io::ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        Pin::new(&mut self.socket).poll_read(cx, buf)
    }
}

impl AsyncWrite for Admitted {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.socket).poll_write(cx, buf)
    }
    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.socket).poll_flush(cx)
    }
    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.socket).poll_shutdown(cx)
    }
    fn is_write_vectored(&self) -> bool {
        self.socket.is_write_vectored()
    }
    fn poll_write_vectored(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[io::IoSlice<'_>],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.socket).poll_write_vectored(cx, buf)
    }
}

fn serve_tcp(listener: TcpListener, secure: bool, state: Arc<State>) -> CancellationToken {
    let stop = state.shutdown.child_token();
    let cancel = stop.clone();
    state.tasks.clone().spawn(async move {
        loop {
            let accepted = tokio::select! {
                biased;
                _=cancel.cancelled()=>break,
                accepted=listener.accept()=>accepted,
            };
            let Ok((socket, peer)) = accepted else {
                sleep(Duration::from_millis(50)).await;
                continue;
            };
            let Ok(permit) = state.connections.clone().try_acquire_owned() else {
                state.refuse();
                continue;
            };
            let _ = socket.set_nodelay(true);
            let server = state.clone();
            let shutdown = cancel.clone();
            state.tasks.spawn(async move {
                let socket = Admitted {
                    socket,
                    _slot: permit,
                };
                if secure {
                    let Some(config) = server.live.load().tls.as_ref().map(|t| t.config()) else {
                        return;
                    };
                    let handshake = TlsAcceptor::from(config).accept(socket);
                    let Ok(Ok(mut io)) = (tokio::select! { _=shutdown.cancelled()=>return, result=timeout(
                        Duration::from_secs(server.limits.header_timeout_s),
                        handshake,
                    )=>result })
                    else {
                        return;
                    };
                    let (_, session) = io.get_ref();
                    if session.alpn_protocol() == Some(b"acme-tls/1") {
                        let _ = io.shutdown().await;
                        return;
                    }
                    let h2 = session.alpn_protocol() == Some(b"h2");
                    let Some(name) = session.server_name().map(str::to_ascii_lowercase) else {
                        return;
                    };
                    http(io, server, peer, Some(name), h2, shutdown).await;
                } else {
                    http(socket, server, peer, None, false, shutdown).await;
                }
            });
        }
    });
    stop
}

// Hyper dispatches h2 streams separately from the connection driver. Track
// those tasks too, including when a slow peer exhausts its flow-control window.
#[derive(Clone)]
struct H2Tasks(Arc<State>);
impl<F: Future<Output = ()> + Send + 'static> hyper::rt::Executor<F> for H2Tasks {
    fn execute(&self, task: F) {
        self.0.spawn_stream(task);
    }
}

impl State {
    pub(crate) fn spawn_stream<F>(&self, task: F)
    where
        F: Future + Send + 'static,
        F::Output: Send,
    {
        let force = self.force.clone();
        self.tasks.spawn(async move {
            tokio::select! {_=force.cancelled()=>(),_=task=>()}
        });
    }
}

async fn http<T: AsyncRead + AsyncWrite + Unpin + Send + 'static>(
    io: T,
    state: Arc<State>,
    peer: SocketAddr,
    sni: Option<String>,
    h2: bool,
    shutdown: CancellationToken,
) {
    let lim = state.limits;
    let grace = Duration::from_secs(lim.grace_s);
    // The negotiated name belongs to the connection, including concurrent streams.
    let sni = sni.map(Arc::<str>::from);
    let exec = h2.then(|| H2Tasks(state.clone()));
    let state = Session::new(state);
    let service = service_fn(move |req: Request<Incoming>| {
        let server = state.clone();
        let name = sni.clone();
        async move {
            let req = req.map(|b| {
                // Hyper guarantees that an ended incoming stream has no further
                // data or trailers. Upgrade handles live in request extensions.
                if hyper::body::Body::is_end_stream(&b) {
                    http_body_util::Empty::<bytes::Bytes>::new()
                        .map_err(|never| match never {})
                        .boxed_unsync()
                } else {
                    b.map_err(|e| Box::new(e) as BoxError).boxed_unsync()
                }
            });
            Ok::<_, Infallible>(server.process(req, peer, name.as_deref()).await)
        }
    });
    let mut timed = tokio_io_timeout::TimeoutStream::new(io);
    timed.set_write_timeout(Some(Duration::from_secs(lim.body_idle_s)));
    let io = TokioIo::new(Box::pin(timed));
    if let Some(exec) = exec {
        let conn = http2::Builder::new(exec)
            .timer(TokioTimer::new())
            .max_concurrent_streams(lim.streams)
            .max_header_list_size(lim.header_bytes as u32)
            .keep_alive_interval(Duration::from_secs(lim.body_idle_s))
            .keep_alive_timeout(Duration::from_secs(lim.header_timeout_s))
            .serve_connection(io, service);
        tokio::pin!(conn);
        tokio::select! {
            _=&mut conn=>(),
            _=shutdown.cancelled()=>{conn.as_mut().graceful_shutdown();let _=timeout(grace,conn).await;}
        }
    } else {
        let conn = http1::Builder::new()
            .timer(TokioTimer::new())
            .header_read_timeout(Duration::from_secs(lim.header_timeout_s))
            .max_buf_size(lim.header_bytes)
            .max_header_size(lim.header_bytes)
            .serve_connection(io, service)
            .with_upgrades();
        tokio::pin!(conn);
        tokio::select! {
            _=&mut conn=>(),
            _=shutdown.cancelled()=>{conn.as_mut().graceful_shutdown();let _=timeout(grace,conn).await;}
        }
    }
}
