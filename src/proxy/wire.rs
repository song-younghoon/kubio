// Keep the plaintext HTTP connection state independent of the TLS session size.
// All TLS I/O and connection metadata (notably negotiated ALPN) stay with rustls.
use std::{
    io::{self, IoSlice},
    pin::Pin,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering::Relaxed},
    },
    task::{Context, Poll},
};

use hyper::rt::{Read, ReadBufCursor, Write};
use hyper_rustls::MaybeHttpsStream;
use hyper_util::{
    client::legacy::connect::{Connected, Connection},
    rt::TokioIo,
};
use tokio::net::TcpStream;

type Tcp = TokioIo<TcpStream>;

// The connector is below Hyper's pool, so this marker belongs to one
// successfully established transport (including speculative connections).
// Hyper can release the socket before delivering the last response. Account
// for "no headers" only after the final metadata reference is gone.
pub(super) struct ConnectionStats {
    counters: Arc<super::Counters>,
    seen: AtomicBool,
}

impl Drop for ConnectionStats {
    fn drop(&mut self) {
        if !self.seen.load(Relaxed) {
            self.counters
                .upstream_no_headers_total
                .fetch_add(1, Relaxed);
        }
    }
}

pub(super) enum Wire {
    Plain(Tcp, Arc<ConnectionStats>),
    Tls(Box<(MaybeHttpsStream<Tcp>, Arc<ConnectionStats>)>),
}

impl Wire {
    pub(super) fn new(stream: MaybeHttpsStream<Tcp>, counters: Arc<super::Counters>) -> Self {
        counters.upstream_opened_total.fetch_add(1, Relaxed);
        let marker = Arc::new(ConnectionStats {
            counters,
            seen: AtomicBool::new(false),
        });
        match stream {
            MaybeHttpsStream::Http(socket) => Self::Plain(socket, marker),
            tls => Self::Tls(Box::new((tls, marker))),
        }
    }

    pub(super) fn received(extensions: &mut http::Extensions) {
        if let Some(marker) = extensions.remove::<Arc<ConnectionStats>>() {
            // HTTP/2 streams may finish out of dispatch order.
            let reused = marker.seen.load(Relaxed) || marker.seen.swap(true, Relaxed);
            let c = &marker.counters;
            if reused {
                &c.upstream_reused_total
            } else {
                &c.upstream_first_headers_total
            }
            .fetch_add(1, Relaxed);
        }
    }

    fn marker(&self) -> &Arc<ConnectionStats> {
        match self {
            Self::Plain(_, marker) => marker,
            Self::Tls(s) => &s.1,
        }
    }
}

impl Drop for Wire {
    fn drop(&mut self) {
        self.marker()
            .counters
            .upstream_closed_total
            .fetch_add(1, Relaxed);
    }
}

impl Connection for Wire {
    fn connected(&self) -> Connected {
        match self {
            Self::Plain(s, _) => s.connected(),
            Self::Tls(s) => s.0.connected(),
        }
        .extra(self.marker().clone())
    }
}

impl Read for Wire {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: ReadBufCursor<'_>,
    ) -> Poll<io::Result<()>> {
        match self.get_mut() {
            Self::Plain(s, _) => Pin::new(s).poll_read(cx, buf),
            Self::Tls(s) => Pin::new(&mut s.0).poll_read(cx, buf),
        }
    }
}

impl Write for Wire {
    fn poll_write(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        match self.get_mut() {
            Self::Plain(s, _) => Pin::new(s).poll_write(cx, buf),
            Self::Tls(s) => Pin::new(&mut s.0).poll_write(cx, buf),
        }
    }

    fn poll_write_vectored(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        bufs: &[IoSlice<'_>],
    ) -> Poll<io::Result<usize>> {
        match self.get_mut() {
            Self::Plain(s, _) => match bufs {
                [one] => Pin::new(s).poll_write(cx, one),
                _ => Pin::new(s).poll_write_vectored(cx, bufs),
            },
            Self::Tls(s) => Pin::new(&mut s.0).poll_write_vectored(cx, bufs),
        }
    }

    fn is_write_vectored(&self) -> bool {
        match self {
            Self::Plain(s, _) => s.is_write_vectored(),
            Self::Tls(s) => s.0.is_write_vectored(),
        }
    }

    fn poll_flush(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        match self.get_mut() {
            Self::Plain(s, _) => Pin::new(s).poll_flush(cx),
            Self::Tls(s) => Pin::new(&mut s.0).poll_flush(cx),
        }
    }

    fn poll_shutdown(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        match self.get_mut() {
            Self::Plain(s, _) => Pin::new(s).poll_shutdown(cx),
            Self::Tls(s) => Pin::new(&mut s.0).poll_shutdown(cx),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plaintext_does_not_reserve_a_tls_session() {
        assert!(size_of::<Wire>() < size_of::<MaybeHttpsStream<Tcp>>());
        assert!(size_of::<Wire>() <= size_of::<Tcp>() + size_of::<usize>());
    }

    #[test]
    fn metadata_counts_first_and_subsequent_headers_even_after_close() {
        let counters = Arc::new(super::super::Counters::default());
        let marker = || {
            Arc::new(ConnectionStats {
                counters: counters.clone(),
                seen: AtomicBool::new(false),
            })
        };
        let conn = Connected::new().extra(marker());
        let mut responses = [(); 3].map(|_| {
            let mut ext = http::Extensions::new();
            conn.get_extras(&mut ext);
            ext
        });
        drop(conn);
        assert_eq!(counters.upstream_no_headers_total.load(Relaxed), 0);
        for response in &mut responses {
            Wire::received(response);
            Wire::received(response);
        }
        assert_eq!(counters.upstream_first_headers_total.load(Relaxed), 1);
        assert_eq!(counters.upstream_reused_total.load(Relaxed), 2);
        assert_eq!(counters.upstream_no_headers_total.load(Relaxed), 0);
        drop(marker());
        assert_eq!(counters.upstream_no_headers_total.load(Relaxed), 1);
    }
}
