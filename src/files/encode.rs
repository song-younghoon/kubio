//! Content coding negotiation shared by file and application responses.
use std::io::{self, Write};

use bytes::Bytes;
use futures_util::stream;
use http::{HeaderMap, Method, Response, StatusCode, header::*, request::Parts};
use http_body_util::{BodyExt, StreamBody};
use hyper::body::{Body as _, Frame};
use tokio::sync::{Semaphore, SemaphorePermit};

use crate::{Body, BoxError, reply};

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) enum Coding {
    Zstd,
    Gzip,
}

impl Coding {
    pub(super) fn name(self) -> &'static str {
        match self {
            Self::Gzip => "gzip",
            Self::Zstd => "zstd",
        }
    }
    pub(super) fn extension(self) -> &'static str {
        match self {
            Self::Gzip => "gz",
            Self::Zstd => "zst",
        }
    }
}

#[derive(Clone, Copy)]
pub(super) struct Preferences {
    pub preferred: Option<Coding>,
    pub identity: bool,
}

fn tokens(h: &HeaderMap, name: HeaderName) -> impl Iterator<Item = &str> {
    h.get_all(name)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|v| v.split(','))
        .map(str::trim)
}

fn no_transform(h: &HeaderMap) -> bool {
    tokens(h, CACHE_CONTROL).any(|v| v.eq_ignore_ascii_case("no-transform"))
}

fn quality(param: &str) -> Option<u16> {
    let (key, raw) = param.trim().split_once('=')?;
    if !key.eq_ignore_ascii_case("q") {
        return None;
    }
    let (major, minor) = raw.split_once('.').unwrap_or((raw, ""));
    if minor.len() > 3 || !minor.bytes().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let frac = minor.bytes().fold(0u16, |a, c| a * 10 + (c - b'0') as u16);
    match major {
        "0" => Some(frac * 10u16.pow(3 - minor.len() as u32)),
        "1" if frac == 0 => Some(1000),
        _ => None,
    }
}

impl Preferences {
    pub fn parse(h: &HeaderMap, compress: bool) -> Self {
        let (mut gzip, mut zstd, mut identity, mut star) = (None, None, None, None);
        for token in tokens(h, ACCEPT_ENCODING) {
            let (name, q) = token
                .split_once(';')
                .map_or((token, 1000), |(s, p)| (s.trim(), quality(p).unwrap_or(0)));
            if name.eq_ignore_ascii_case("gzip") {
                gzip = Some(q);
            } else if name.eq_ignore_ascii_case("zstd") {
                zstd = Some(q);
            } else if name.eq_ignore_ascii_case("identity") {
                identity = Some(q);
            } else if name == "*" {
                star = Some(q);
            }
        }
        let gz = gzip.or(star).unwrap_or(0);
        let zs = zstd.or(star).unwrap_or(0);
        let preferred = if !compress
            || no_transform(h)
            || gz.max(zs) == 0
            || identity.unwrap_or(0) > gz.max(zs)
        {
            None
        } else if zs >= gz {
            Some(Coding::Zstd)
        } else {
            Some(Coding::Gzip)
        };
        Self {
            preferred,
            identity: identity.or(star) != Some(0),
        }
    }
}

pub(super) fn eligible(mime: &str, length: Option<u64>, identity: bool) -> bool {
    if identity && length.is_some_and(|l| l < 512) {
        return false;
    }
    let mime = mime.split(';').next().unwrap_or_default().trim();
    mime != "text/event-stream"
        && (mime.starts_with("text/")
            || matches!(
                mime,
                "application/json"
                    | "application/xml"
                    | "application/javascript"
                    | "application/wasm"
            )
            || mime.ends_with("+json")
            || mime.ends_with("+xml"))
}

pub(super) fn not_acceptable() -> Response<Body> {
    let mut res = reply(406, "");
    res.headers_mut()
        .insert(VARY, HeaderValue::from_static("Accept-Encoding"));
    res
}

pub fn compress(req: &Parts, mut res: Response<Body>) -> Response<Body> {
    if res.status() != StatusCode::OK
        || res.headers().contains_key(CONTENT_ENCODING)
        || res.headers().contains_key(CONTENT_RANGE)
        || no_transform(res.headers())
    {
        return res;
    }
    if !tokens(res.headers(), VARY).any(|s| s == "*" || s.eq_ignore_ascii_case("Accept-Encoding")) {
        res.headers_mut()
            .append(VARY, HeaderValue::from_static("Accept-Encoding"));
    }
    let prefs = Preferences::parse(&req.headers, true);
    let mime = res
        .headers()
        .get(CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("text/plain");
    let length = res
        .headers()
        .get(CONTENT_LENGTH)
        .and_then(|v| v.to_str().ok()?.parse().ok())
        .or_else(|| res.body().size_hint().exact());
    let Some(coding) = prefs
        .preferred
        .filter(|_| eligible(mime, length, prefs.identity))
    else {
        return if prefs.identity {
            res
        } else {
            not_acceptable()
        };
    };
    let h = res.headers_mut();
    // Upstream strong validators and digests describe the unencoded data.
    h.remove(CONTENT_LENGTH);
    h.remove(ACCEPT_RANGES);
    h.remove(ETAG);
    h.remove("content-md5");
    h.remove("content-digest");
    h.insert(CONTENT_ENCODING, HeaderValue::from_static(coding.name()));
    if req.method == Method::HEAD {
        return res;
    }
    let (parts, body) = res.into_parts();
    match stream_body(body, coding) {
        Some(encoded) => Response::from_parts(parts, encoded),
        None => reply(503, ""),
    }
}

enum Encoder {
    Gzip(flate2::write::GzEncoder<Vec<u8>>),
    Zstd(zstd::stream::write::Encoder<'static, Vec<u8>>),
}

impl Encoder {
    fn new(coding: Coding) -> io::Result<Self> {
        Ok(match coding {
            Coding::Gzip => Self::Gzip(flate2::write::GzEncoder::new(
                Vec::new(),
                flate2::Compression::fast(),
            )),
            Coding::Zstd => Self::Zstd(zstd::stream::write::Encoder::new(Vec::new(), 1)?),
        })
    }

    fn write(&mut self, chunk: &[u8]) -> io::Result<Vec<u8>> {
        match self {
            Self::Gzip(enc) => {
                enc.write_all(chunk)?;
                Ok(std::mem::take(enc.get_mut()))
            }
            Self::Zstd(enc) => {
                enc.write_all(chunk)?;
                Ok(std::mem::take(enc.get_mut()))
            }
        }
    }

    fn finish(self) -> io::Result<Vec<u8>> {
        match self {
            Self::Gzip(enc) => enc.finish(),
            Self::Zstd(enc) => enc.finish(),
        }
    }
}

struct State {
    input: Body,
    pending: Bytes,
    encoder: Option<Encoder>,
    trailers: Option<HeaderMap>,
    done: bool,
    _permit: SemaphorePermit<'static>,
}

// Keep one codec per response and consume at most one input frame at a time.
// Moving the state (including its permit) into the blocking task also bounds
// the work left behind when a client goes away mid-compression.
pub(super) fn stream_body(input: Body, coding: Coding) -> Option<Body> {
    static CODECS: Semaphore = Semaphore::const_new(32);
    let start = State {
        input,
        pending: Bytes::new(),
        encoder: None,
        trailers: None,
        done: false,
        _permit: CODECS.try_acquire().ok()?,
    };
    let frames = stream::try_unfold(start, move |mut state| async move {
        loop {
            if state.done {
                return Ok::<_, BoxError>(
                    state.trailers.take().map(|t| (Frame::trailers(t), state)),
                );
            }
            if state.pending.is_empty() {
                match state.input.frame().await.transpose()? {
                    Some(frame) => match frame.into_data() {
                        Ok(data) => state.pending = data,
                        Err(frame) => {
                            state.trailers = frame.into_trailers().ok();
                            state.done = true;
                        }
                    },
                    None => state.done = true,
                }
            }
            let (next, bytes) = tokio::task::spawn_blocking(move || {
                let mut encoder = match state.encoder.take() {
                    Some(enc) => enc,
                    None => Encoder::new(coding)?,
                };
                let data = if state.done {
                    encoder.finish()?
                } else {
                    let chunk = state.pending.split_to(state.pending.len().min(64 * 1024));
                    let mut data = encoder.write(&chunk)?;
                    // A known final frame can finish in the same blocking job.
                    // An unknown end still needs another poll for bytes or trailers.
                    if state.pending.is_empty() && state.input.is_end_stream() {
                        data.extend(encoder.finish()?);
                        state.done = true;
                    } else {
                        state.encoder = Some(encoder);
                    }
                    data
                };
                Ok::<_, io::Error>((state, data))
            })
            .await??;
            state = next;
            if !bytes.is_empty() {
                return Ok(Some((Frame::data(Bytes::from(bytes)), state)));
            }
        }
    });
    Some(StreamBody::new(frames).boxed_unsync())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preferences() {
        for (value, encoding, identity) in [
            ("gzip, zstd", Some(Coding::Zstd), true),
            ("gzip;q=0.55, zstd;q=0.120", Some(Coding::Gzip), true),
            ("gzip;q=0.1, identity;q=0.2", None, true),
            ("gzip;q=0, *;q=0", None, false),
            ("identity, *;q=0", None, true),
            ("gzip;q=2, zstd;q=1.1", None, true),
        ] {
            let mut headers = HeaderMap::new();
            headers.insert(ACCEPT_ENCODING, value.parse().unwrap());
            let prefs = Preferences::parse(&headers, true);
            assert_eq!(prefs.preferred, encoding);
            assert_eq!(prefs.identity, identity);
        }
    }

    #[tokio::test]
    async fn preserve_trailers() {
        let mut trailers = HeaderMap::new();
        trailers.insert("x-result", HeaderValue::from_static("ok"));
        let data = Bytes::from(vec![9; 160_000]);
        let frames = [
            Ok::<_, BoxError>(Frame::data(data.clone())),
            Ok(Frame::trailers(trailers)),
        ];
        let input = StreamBody::new(stream::iter(frames)).boxed_unsync();
        let output = stream_body(input, Coding::Zstd)
            .unwrap()
            .collect()
            .await
            .unwrap();
        assert_eq!(output.trailers().unwrap()["x-result"], "ok");
        assert_eq!(zstd::decode_all(&output.to_bytes()[..]).unwrap(), data);
    }
}
