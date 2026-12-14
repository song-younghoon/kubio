mod admin;
mod data;
use crate::{
    Body, BoxError,
    config::{Config, Limits},
    tls,
};
pub use admin::{command, run};
use arc_swap::ArcSwap;
use http::Request;
use http_body_util::BodyExt;
use hyper::{
    body::Incoming,
    server::conn::{http1, http2},
    service::service_fn,
};
use hyper_util::rt::{TokioExecutor, TokioIo, TokioTimer};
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
    pub config: Config,
    pub tls: Option<Arc<tls::Service>>,
    retired: CancellationToken,
}

impl Generation {
    async fn prepare(mut config: Config) -> Result<Self, String> {
        let tls = match config.plan.take() {
            Some(p) => Some(p.activate().await?),
            None => None,
        };
        Ok(Self {
            config,
            tls,
            retired: CancellationToken::new(),
        })
    }

    fn start(&self) {
        if let Some(t) = &self.tls {
            t.start();
        }
        for pool in &self.config.pools {
            pool.start()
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
}

pub(crate) struct State {
    live: ArcSwap<Generation>,
    pub limits: Limits,
    pub connections: Arc<Semaphore>,
    requests: Arc<Semaphore>,
    pub shutdown: CancellationToken,
    pub tasks: TaskTracker,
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
                    let Ok(Ok(mut io)) = timeout(
                        Duration::from_secs(server.limits.header_timeout_s),
                        handshake,
                    )
                    .await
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
    let service = service_fn(move |req: Request<Incoming>| {
        let server = state.clone();
        let name = sni.clone();
        async move {
            let req = req.map(|b| b.map_err(|e| Box::new(e) as BoxError).boxed_unsync());
            Ok::<_, Infallible>(server.process(req, peer, name.as_deref()).await)
        }
    });
    let mut timed = tokio_io_timeout::TimeoutStream::new(io);
    timed.set_write_timeout(Some(Duration::from_secs(lim.body_idle_s)));
    let io = TokioIo::new(Box::pin(timed));
    if h2 {
        let conn = http2::Builder::new(TokioExecutor::new())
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
