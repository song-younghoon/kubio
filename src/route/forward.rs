//! Explicit, request-scoped external authentication. A legacy URL does not opt
//! into these semantics. The original body stays with the caller during GET.
use super::{Headers, Pairs};
use crate::{Body, BoxError, full, proxy, reply};
use bytes::Bytes;
use http::{
    HeaderMap, HeaderName, HeaderValue, Request, Response, Uri,
    header::{AUTHORIZATION, CONNECTION, COOKIE, HOST},
    request::Parts,
};
use http_body_util::BodyExt;
use hyper::body::{Body as HttpBody, Frame, SizeHint};
use serde::Deserialize;
use std::{
    net::SocketAddr,
    path::Path,
    pin::Pin,
    sync::Arc,
    task::{Context, Poll},
    time::Duration,
};

#[derive(Deserialize)]
#[serde(untagged)]
pub(super) enum Setting {
    Legacy(String),
    Session(Config),
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Config {
    url: String,
    strip_credentials: bool,
    #[serde(default)]
    copy_headers: Pairs,
    timeout_ms: Option<u64>,
    max_in_flight: Option<usize>,
}

pub(super) struct Policy {
    uri: Uri,
    pool: Arc<proxy::Pool>,
    mapping: Vec<(HeaderName, HeaderName)>,
    timeout: Duration,
}

#[derive(Clone)]
pub(crate) struct Verified(Headers);

impl Verified {
    pub(crate) fn inject(self, headers: &mut HeaderMap) {
        for (name, value) in self.0 {
            headers.insert(name, value);
        }
    }
}

fn role(name: &str) -> Option<bool> {
    match name {
        "remote-user" | "x-authenticated-user" => Some(true),
        "remote-groups" | "x-authenticated-groups" => Some(false),
        _ => None,
    }
}

pub(super) fn reserved(name: &str) -> bool {
    role(name).is_some() || (name.contains('_') && role(&name.replace('_', "-")).is_some())
}

pub(super) fn scrub(headers: &mut HeaderMap) {
    for key in [
        "remote-user",
        "remote-groups",
        "x-authenticated-user",
        "x-authenticated-groups",
    ] {
        headers.remove(key);
    }
    for key in [
        "remote_user",
        "remote_groups",
        "x_authenticated_user",
        "x-authenticated_user",
        "x_authenticated-user",
        "x_authenticated_groups",
        "x-authenticated_groups",
        "x_authenticated-groups",
    ] {
        headers.remove(key);
    }
}

// Preserve Content-Length, flow control, and upgrade eligibility while filtering
// both trailer directions, including public branches sharing the same origin.
pub(super) struct Scoped(pub(super) Body);
impl HttpBody for Scoped {
    type Data = Bytes;
    type Error = BoxError;
    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, BoxError>>> {
        let mut next = Pin::new(&mut self.0).poll_frame(cx);
        if let Poll::Ready(Some(Ok(frame))) = &mut next
            && let Some(headers) = frame.trailers_mut()
        {
            scrub(headers);
        }
        next
    }
    fn is_end_stream(&self) -> bool {
        self.0.is_end_stream()
    }
    fn size_hint(&self) -> SizeHint {
        self.0.size_hint()
    }
}

fn mapping(fields: Pairs) -> Result<Vec<(HeaderName, HeaderName)>, String> {
    let invalid = "forward_auth.copy_headers: choose one user and optionally one groups mapping using Remote- or X-Authenticated- names";
    if fields.len() > 2 {
        return Err(invalid.into());
    }
    let mut chosen = [false; 2];
    let mut result = Vec::new();
    for (from, to) in fields {
        let from = HeaderName::try_from(from).map_err(|_| invalid)?;
        let to = HeaderName::try_from(to).map_err(|_| invalid)?;
        let user = role(from.as_str()).ok_or(invalid)?;
        if role(to.as_str()) != Some(user) || std::mem::replace(&mut chosen[user as usize], true) {
            return Err(invalid.into());
        }
        result.push((from, to));
    }
    if chosen[0] && !chosen[1] {
        return Err(invalid.into());
    }
    Ok(result)
}

impl Config {
    pub(super) fn prepare(
        self,
        base: &Path,
        pools: &mut Vec<Arc<proxy::Pool>>,
    ) -> Result<Policy, String> {
        let invalid = "forward_auth.url: use a fixed HTTP(S) origin and absolute path without query or credentials";
        let uri: Uri = self.url.parse().map_err(|_| invalid)?;
        let scheme = uri
            .scheme_str()
            .filter(|s| matches!(*s, "http" | "https"))
            .ok_or(invalid)?;
        let host = uri.authority().ok_or(invalid)?;
        if self.url.contains(['@', '#', '?', '{', '}', '\\'])
            || uri.path().starts_with("//")
            || super::safe_path(uri.path()).is_none()
        {
            return Err(invalid.into());
        }
        if !self.strip_credentials {
            return Err("forward_auth.strip_credentials must be true".into());
        }
        let mapping = mapping(self.copy_headers)?;
        let ms = self.timeout_ms.unwrap_or(5000);
        let limit = self.max_in_flight.unwrap_or(128);
        if !(1..=60000).contains(&ms) || !(1..=128).contains(&limit) {
            return Err("forward_auth.timeout_ms: 1..60000, max_in_flight: 1..128".into());
        }
        let pool = Arc::new(
            proxy::Config::session(format!("{scheme}://{host}"), ms, limit).prepare(base)?,
        );
        pools.push(pool.clone());
        Ok(Policy {
            uri,
            pool,
            mapping,
            timeout: Duration::from_millis(ms),
        })
    }
}

fn extract(headers: &HeaderMap, mapping: &[(HeaderName, HeaderName)]) -> Result<Verified, ()> {
    let mut verified = Vec::new();
    let mut total = 0;
    for (from, to) in mapping {
        let mut values = headers.get_all(from).iter();
        let Some(value) = values.next() else { continue };
        if values.next().is_some() {
            return Err(());
        }
        if value.is_empty() {
            continue;
        }
        let b = value.as_bytes();
        let user = role(from.as_str()) == Some(true);
        total += b.len();
        if total > 1152
            || b.len() > if user { 256 } else { 1024 }
            || b.trim_ascii() != b
            || b.iter().any(|c| !(32..=126).contains(c))
            || (user && b.contains(&b','))
        {
            return Err(());
        }
        let mut value = value.clone();
        value.set_sensitive(true);
        verified.push((to.clone(), value));
    }
    Ok(Verified(verified))
}

// The pool pins the network destination. Keep the original authority
// available until proxy forwarding headers have been reconstructed.
pub(super) fn request(
    req: &Parts,
    path: Option<http::uri::PathAndQuery>,
) -> Result<Request<Body>, u16> {
    let mut auth = Request::new(full(""));
    let mut parts = req.uri.clone().into_parts();
    parts.path_and_query = path;
    *auth.uri_mut() = Uri::from_parts(parts).map_err(|_| 400u16)?;
    for key in [HOST, AUTHORIZATION, COOKIE] {
        for value in req.headers.get_all(&key) {
            auth.headers_mut().append(&key, value.clone());
        }
    }
    auth.headers_mut().insert(
        "x-forwarded-method",
        HeaderValue::try_from(req.method.as_str()).map_err(|_| 400u16)?,
    );
    let original = req.uri.path_and_query().ok_or(400u16)?;
    auth.headers_mut().insert(
        "x-forwarded-uri",
        HeaderValue::try_from(original.as_str()).map_err(|_| 400u16)?,
    );
    Ok(auth)
}

impl Policy {
    pub(super) async fn verify(
        &self,
        req: &mut Parts,
        peer: SocketAddr,
        tls: bool,
    ) -> Result<(), Response<Body>> {
        if !tls
            || req.headers.get_all(AUTHORIZATION).iter().nth(1).is_some()
            || req
                .headers
                .get_all(CONNECTION)
                .iter()
                .flat_map(|v| v.as_bytes().split(|&b| b == b','))
                .any(|v| {
                    [b"authorization".as_slice(), b"cookie"]
                        .iter()
                        .any(|name| v.trim_ascii().eq_ignore_ascii_case(name))
                })
        {
            return Err(reply(400, "invalid authentication request"));
        }
        let mut path = self.uri.path().to_owned();
        if let Some(q) = req.uri.query() {
            path.push('?');
            path.push_str(q);
        }
        let auth = request(req, Some(path.parse().map_err(|_| reply(414, ""))?))
            .map_err(|status| reply(status, ""))?;
        let decision = tokio::time::timeout(self.timeout, self.decide(auth, peer, tls))
            .await
            .map_err(|_| reply(504, "authentication timeout"))??;
        req.headers.remove(AUTHORIZATION);
        req.headers.remove(COOKIE);
        req.extensions.insert(decision);
        Ok(())
    }

    async fn decide(
        &self,
        auth: Request<Body>,
        peer: SocketAddr,
        tls: bool,
    ) -> Result<Verified, Response<Body>> {
        let res = self.pool.send_auth(auth, peer, tls, true).await;
        let (mut head, mut body) = res.into_parts();
        let mut bytes = Vec::new();
        let mut left = 65536usize;
        while let Some(frame) = body.frame().await {
            let frame = frame.map_err(|_| reply(502, "invalid authentication response"))?;
            if let Some(data) = frame.data_ref() {
                left = left
                    .checked_sub(data.len())
                    .ok_or_else(|| reply(502, "authentication response too large"))?;
                if !head.status.is_success() {
                    bytes.extend_from_slice(data);
                }
            }
        }
        if !head.status.is_success() {
            scrub(&mut head.headers);
            return Err(Response::from_parts(head, full(bytes)));
        }
        extract(&head.headers, &self.mapping)
            .map_err(|_| reply(502, "invalid authentication identity"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn names(from: &str, to: &str) -> Pairs {
        Pairs::from([(from.into(), to.into())])
    }

    #[test]
    fn field_roles_and_aliases_are_closed() {
        for invalid in [
            "Cookie",
            "Authorization",
            "X-Real-IP",
            "Remote_User",
            "Host",
            "Remote-Groups",
            "X-Authenticated_Groups",
            "Connection",
            "Content-Length",
        ] {
            assert!(mapping(names(invalid, "Remote-User")).is_err());
            assert!(mapping(names("Remote-User", invalid)).is_err());
        }
        let mut pairs = names("remote-user", "Remote-User");
        pairs.insert("Remote-User".into(), "X-Authenticated-User".into());
        assert!(mapping(pairs).is_err());
        let mut h = HeaderMap::new();
        for name in [
            "remote-user",
            "remote-groups",
            "x-authenticated-user",
            "x-authenticated-groups",
        ] {
            for mask in 0..4 {
                let mut bit = 1;
                let alias = name
                    .chars()
                    .map(|ch| {
                        if ch == '-' {
                            let c = if mask & bit == 0 { '-' } else { '_' };
                            bit *= 2;
                            c
                        } else {
                            ch
                        }
                    })
                    .collect::<String>();
                assert!(reserved(&alias));
                h.append(
                    HeaderName::try_from(alias).unwrap(),
                    HeaderValue::from_static("test"),
                );
            }
        }
        h.insert("x-other", HeaderValue::from_static("test"));
        scrub(&mut h);
        assert_eq!(h.len(), 1);
        assert!(h.contains_key("x-other"));
    }

    #[test]
    fn reject_ambiguous_or_partial_identity() {
        let mut pairs = names("remote-user", "X-Authenticated-User");
        pairs.insert("remote-groups".into(), "X-Authenticated-Groups".into());
        let policy = mapping(pairs).unwrap();
        let mut h = HeaderMap::new();
        assert!(extract(&h, &policy).unwrap().0.is_empty());
        for value in [b" ".as_slice(), b"a,b", b"a\tb", b"\xff"] {
            h.insert("remote-user", HeaderValue::from_bytes(value).unwrap());
            assert!(extract(&h, &policy).is_err());
        }
        for (user, group, ok) in [
            (256, 896, true),
            (256, 897, false),
            (257, 1, false),
            (1, 1024, true),
            (1, 1025, false),
        ] {
            h.insert(
                "remote-user",
                HeaderValue::try_from("a".repeat(user)).unwrap(),
            );
            h.insert(
                "remote-groups",
                HeaderValue::try_from("b".repeat(group)).unwrap(),
            );
            assert_eq!(extract(&h, &policy).is_ok(), ok);
        }
        h.insert("remote-groups", HeaderValue::from_static("a, b"));
        assert!(
            extract(&h, &policy)
                .unwrap()
                .0
                .iter()
                .all(|(_, v)| v.is_sensitive())
        );
        h.append("remote-groups", HeaderValue::from_static(""));
        assert!(extract(&h, &policy).is_err());
    }

    #[test]
    fn explicit_policy_never_falls_back_to_legacy() {
        assert!(matches!(
            toml::from_str::<super::super::RawRoute>("forward_auth='http://gateway/auth'")
                .unwrap()
                .forward_auth
                .unwrap()
                .get_ref(),
            Setting::Legacy(_)
        ));
        for bad in [
            "strip_credentials=true, unknown=1",
            "copy_headers={}",
            "strip_credentials=1",
            "strip_credentials=true,strip_credentials=true",
        ] {
            let raw = format!("forward_auth={{url='http://gateway/auth',{bad}}}");
            assert!(toml::from_str::<super::super::RawRoute>(&raw).is_err());
        }
    }
}
