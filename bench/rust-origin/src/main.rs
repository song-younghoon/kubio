//! Loopback HTTP/1 origin. Thread count comes from TOKIO_WORKER_THREADS.
use bytes::Bytes;
use http_body_util::{BodyExt, Full, Limited};
use hyper::{
    Request, Response, StatusCode, Version, body::Incoming, header, server::conn::http1,
    service::service_fn,
};
use hyper_util::rt::TokioIo;
use percent_encoding::percent_decode_str;
use serde_json::json;
use std::{
    convert::Infallible,
    env, io,
    pin::Pin,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, AtomicU64, Ordering::Relaxed},
    },
    task::{Context, Poll},
    time::Duration,
};
use tokio::{
    io::{AsyncRead, ReadBuf, join},
    net::{TcpListener, tcp::ReadHalf},
    time::{Instant, Sleep, sleep},
};
use tokio_io_timeout::TimeoutWriter;

#[derive(Default)]
struct Stats {
    calls: u64,
    connections: u64,
    h1: u64,
    method: String,
    uri: String,
}

struct Origin {
    small: Bytes,
    large: Bytes,
    stats: Mutex<Stats>,
}

// Hyper combines idle and header deadlines. Start the shorter header timer on
// the first byte of the next request so Go and Rust can both keep idle sockets.
const IDLE: u64 = 30;
const HEADER: Duration = Duration::from_secs(3);
const READ: u64 = 10;

struct Reader<'a> {
    stream: ReadHalf<'a>,
    next_timeout: &'a AtomicU64,
    idle: bool,
    timer: Pin<Box<Sleep>>,
}

impl AsyncRead for Reader<'_> {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let this = self.get_mut();
        let seconds = this.next_timeout.swap(0, Relaxed);
        if seconds != 0 {
            this.idle = seconds == IDLE;
            this.timer
                .as_mut()
                .reset(Instant::now() + Duration::from_secs(seconds));
        }
        match Pin::new(&mut this.stream).poll_read(cx, buf) {
            Poll::Pending if this.timer.as_mut().poll(cx).is_ready() => {
                Poll::Ready(Err(io::ErrorKind::TimedOut.into()))
            }
            Poll::Ready(Ok(())) if this.idle => {
                this.idle = false;
                this.timer.as_mut().reset(Instant::now() + HEADER);
                Poll::Ready(Ok(()))
            }
            result => result,
        }
    }
}

type Reply = Response<Full<Bytes>>;

fn text(body: Bytes) -> Reply {
    Response::builder()
        .header(header::CONTENT_TYPE, "text/plain; charset=utf-8")
        .body(Full::new(body))
        .unwrap()
}

async fn handle(origin: &Origin, seen: &AtomicBool, req: Request<Incoming>) -> Reply {
    let (parts, body) = req.into_parts();
    let path = percent_decode_str(parts.uri.path()).decode_utf8_lossy();
    let uri = parts.uri.path_and_query().map_or("", |p| p.as_str());
    {
        let mut stats = origin.stats.lock().unwrap();
        if parts.method == "GET" && path == "/__stats" {
            let data = json!({
                "calls": stats.calls, "connections": stats.connections, "h1": stats.h1,
                "method": stats.method, "uri": stats.uri,
            });
            return Response::builder()
                .header(header::CONTENT_TYPE, "application/json")
                .body(Full::new(Bytes::from(format!("{data}\n"))))
                .unwrap();
        }
        stats.calls += 1;
        stats.connections += u64::from(!seen.swap(true, Relaxed));
        stats.h1 += u64::from(parts.version == Version::HTTP_11);
        // Reuse the same buffers across requests. Never retain complete headers.
        parts.method.as_str().clone_into(&mut stats.method);
        uri.clone_into(&mut stats.uri);
    }

    text(match path.as_ref() {
        "/healthz" => Bytes::from_static(b"ok"),
        "/api/big" => origin.large.clone(),
        "/api/echo" => {
            let Ok(data) = Limited::new(body, 4096).collect().await else {
                return Response::builder()
                    .status(StatusCode::PAYLOAD_TOO_LARGE)
                    .header(header::CONTENT_TYPE, "text/plain; charset=utf-8")
                    .header(header::X_CONTENT_TYPE_OPTIONS, "nosniff")
                    .header(header::CONNECTION, "close")
                    .body(Full::new(Bytes::from_static(b"too large\n")))
                    .unwrap();
            };
            let data = data.to_bytes();
            let mut result = Vec::with_capacity(uri.len() + 1 + data.len());
            result.extend_from_slice(uri.as_bytes());
            result.push(b' ');
            result.extend_from_slice(&data);
            Bytes::from(result)
        }
        _ => origin.small.clone(),
    })
}

#[tokio::main]
async fn main() -> io::Result<()> {
    let args: Vec<_> = env::args().skip(1).collect();
    let port = match args.as_slice() {
        [] => 0,
        [flag, value] if flag == "-port" => value.parse::<u16>().expect("invalid port"),
        _ => panic!("usage: rust-origin [-port PORT]"),
    };
    assert!(port == 0 || port >= 1024, "use an unprivileged port");
    let small = Bytes::from("0123456789abcdef".repeat(64));
    let origin = Arc::new(Origin {
        large: Bytes::from(small.repeat(1024)),
        small,
        stats: Mutex::default(),
    });

    let listener = TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, port)).await?;
    println!("{}", listener.local_addr()?);
    loop {
        let (mut socket, _) = listener.accept().await?;
        socket.set_nodelay(true)?;
        let origin = origin.clone();
        tokio::spawn(async move {
            let (stream, writer) = socket.split();
            let next_timeout = AtomicU64::new(0);
            let reader = Reader {
                stream,
                next_timeout: &next_timeout,
                idle: false,
                timer: Box::pin(sleep(HEADER)),
            };
            let mut writer = TimeoutWriter::new(writer);
            writer.set_timeout(Some(Duration::from_secs(15)));
            let io = TokioIo::new(Box::pin(join(reader, writer)));
            let seen = AtomicBool::new(false);
            let service = service_fn(|req| async {
                next_timeout.store(READ, Relaxed);
                let response = handle(&origin, &seen, req).await;
                next_timeout.store(IDLE, Relaxed);
                Ok::<_, Infallible>(response)
            });
            let _ = http1::Builder::new()
                .header_read_timeout(None)
                .serve_connection(io, service)
                .await;
        });
    }
}
