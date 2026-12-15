//! HTTP/3 transport only. Authentication, routing, limits and logging live in State.
use crate::{
    BoxError,
    server::{Generation, State},
};
use bytes::{Buf, Bytes};
use futures_util::stream;
use http::{Response, header::CONTENT_LENGTH};
use http_body_util::{BodyExt, StreamBody};
use hyper::body::Frame;
use quinn::{
    Endpoint, ServerConfig,
    crypto::rustls::{HandshakeData, QuicServerConfig},
};
use std::{net::SocketAddr, sync::Arc, time::Duration};
use tokio::time::timeout;
use tokio_util::sync::CancellationToken;

pub struct Listener {
    addr: SocketAddr,
    endpoint: Endpoint,
    stop: CancellationToken,
}

pub enum Pending {
    Off,
    New(SocketAddr, Endpoint),
    Reuse(ServerConfig),
}

pub fn prepare(g: &Generation, old: Option<&Listener>) -> Result<Pending, String> {
    if !g.config.http3 {
        return Ok(Pending::Off);
    }
    let addr = g.config.https.unwrap();
    let lim = g.config.limits;
    let mut tls = (*g.tls.as_ref().unwrap().config()).clone();
    tls.alpn_protocols = vec![b"h3".to_vec()];
    tls.max_early_data_size = 0;
    let crypto = QuicServerConfig::try_from(tls).map_err(|_| "invalid TLS for QUIC")?;
    let mut cfg = ServerConfig::with_crypto(Arc::new(crypto));
    let mut transport = quinn::TransportConfig::default();
    transport
        .max_concurrent_bidi_streams(lim.streams.into())
        .max_idle_timeout(Some(
            Duration::from_secs(lim.body_idle_s)
                .try_into()
                .map_err(|_| "invalid QUIC idle timeout")?,
        ));
    cfg.transport_config(Arc::new(transport));
    if old.is_some_and(|o| o.addr == addr) {
        return Ok(Pending::Reuse(cfg));
    }
    let endpoint = Endpoint::server(cfg, addr).map_err(|e| format!("QUIC bind {addr}: {e}"))?;
    Ok(Pending::New(addr, endpoint))
}

pub fn apply(listener: &mut Option<Listener>, pending: Pending, state: &Arc<State>) {
    if let Pending::Reuse(cfg) = pending {
        listener
            .as_ref()
            .unwrap()
            .endpoint
            .set_server_config(Some(cfg));
        return;
    }
    if let Some(old) = listener.take() {
        old.stop.cancel();
        old.endpoint.set_server_config(None);
    }
    if let Pending::New(addr, endpoint) = pending {
        let cancel = state.shutdown.child_token();
        *listener = Some(Listener {
            addr,
            endpoint: endpoint.clone(),
            stop: cancel.clone(),
        });
        let state = state.clone();
        state.tasks.clone().spawn(async move {
            loop {
                let incoming = tokio::select! {
                    _=cancel.cancelled()=>break,
                    Some(conn)=endpoint.accept()=>conn,
                    else=>break
                };
                let Ok(permit) = state.connections.clone().try_acquire_owned() else {
                    state.refuse();
                    incoming.refuse();
                    continue;
                };
                let server = state.clone();
                let stop = cancel.clone();
                state.tasks.spawn(async move {
                    let _permit = permit;
                    let _ = serve(server, incoming, stop).await;
                });
            }
        });
    }
}

async fn serve(
    state: Arc<State>,
    incoming: quinn::Incoming,
    stop: CancellationToken,
) -> Result<(), BoxError> {
    let lim = state.limits;
    let headers = Duration::from_secs(lim.header_timeout_s);
    let idle = Duration::from_secs(lim.body_idle_s);
    let connection = tokio::select! { _=stop.cancelled()=>return Ok(()), result=timeout(headers,incoming)=>result?? };
    let peer = connection.remote_address();
    let tls = connection
        .handshake_data()
        .and_then(|d| d.downcast::<HandshakeData>().ok())
        .ok_or("missing TLS")?;
    let sni = Arc::new(tls.server_name.ok_or("missing SNI")?.to_ascii_lowercase());
    let mut session = h3::server::builder()
        .max_field_section_size(lim.header_bytes as u64)
        .build::<_, Bytes>(h3_quinn::Connection::new(connection.clone()))
        .await?;
    let state = crate::server::Session::new(state);
    let mut draining = false;
    let deadline = tokio::time::sleep(Duration::ZERO);
    tokio::pin!(deadline);
    loop {
        let resolver = tokio::select! {
            biased;
            _=stop.cancelled(), if !draining=>{
                let end=tokio::time::Instant::now()+Duration::from_secs(lim.grace_s);
                deadline.as_mut().reset(end);
                tokio::time::timeout_at(end,session.shutdown(0)).await??;
                draining=true;
                continue
            }
            _=&mut deadline, if draining=>{
                connection.close(0u32.into(),b"listener retired");
                break
            }
            next=session.accept()=>match next?{Some(r)=>r,None=>break}
        };
        let server = state.clone();
        let name = sni.clone();
        state.spawn_stream(async move {
            let (request, stream) = timeout(headers, resolver.resolve_request()).await??;
            let (mut tx, rx) = stream.split();
            let h = request.headers();
            if h.get_all(CONTENT_LENGTH).iter().count() > 1
                || h.get(CONTENT_LENGTH)
                    .is_some_and(|v| v.is_empty() || !v.as_bytes().iter().all(u8::is_ascii_digit))
                || h.get_all(http::header::TE)
                    .iter()
                    .any(|v| !v.as_bytes().trim_ascii().eq_ignore_ascii_case(b"trailers"))
                || [
                    "connection",
                    "transfer-encoding",
                    "keep-alive",
                    "proxy-connection",
                    "upgrade",
                ]
                .iter()
                .any(|key| h.contains_key(*key))
            {
                return Err::<(), BoxError>("invalid HTTP/3 headers".into());
            }
            let length = h
                .get(CONTENT_LENGTH)
                .map(|v| v.to_str()?.parse::<usize>().map_err(BoxError::from))
                .transpose()?;
            let frames = stream::try_unfold(Some((rx, length)), |input| async move {
                let Some((mut rx, left)) = input else {
                    return Ok::<_, BoxError>(None);
                };
                if let Some(mut chunk) = rx.recv_data().await? {
                    let len = chunk.remaining();
                    let left = left
                        .map(|n| n.checked_sub(len).ok_or("content-length exceeded"))
                        .transpose()?;
                    let data = chunk.copy_to_bytes(len);
                    return Ok(Some((Frame::data(data), Some((rx, left)))));
                }
                if left.is_some_and(|n| n != 0) {
                    return Err("incomplete content-length".into());
                }
                Ok(rx
                    .recv_trailers()
                    .await?
                    .map(|h| (Frame::trailers(h), None)))
            });
            let req = request.map(|_| StreamBody::new(frames).boxed_unsync());
            let (parts, mut body) = server.process(req, peer, Some(&name)).await.into_parts();
            timeout(idle, tx.send_response(Response::from_parts(parts, ()))).await??;
            while let Some(frame) = body.frame().await {
                match frame?.into_data() {
                    Ok(data) => timeout(idle, tx.send_data(data)).await??,
                    Err(other) => {
                        if let Ok(trailers) = other.into_trailers() {
                            timeout(idle, tx.send_trailers(trailers)).await??;
                            break;
                        }
                    }
                }
            }
            timeout(idle, tx.finish()).await??;
            Ok(())
        });
    }
    Ok(())
}
