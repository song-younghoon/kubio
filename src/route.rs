use crate::{Body, config::Site, files, full, proxy, reply};
use argon2::{Argon2, Params, PasswordHash, PasswordVerifier};
use base64::{Engine, engine::general_purpose::STANDARD};
use bytes::Bytes;
use http::{
    HeaderMap, HeaderName, HeaderValue, Method, Request, Response, Uri, header::*, request::Parts,
};
use percent_encoding::percent_decode_str;
use serde::Deserialize;
use std::{borrow::Cow, collections::HashMap, net::SocketAddr, path::Path, sync::Arc};
use tokio::sync::Semaphore;

type Pairs = HashMap<String, String>;
type Headers = Vec<(HeaderName, HeaderValue)>;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Fixed {
    status: u16,
    #[serde(default)]
    body: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Basic {
    user: String,
    hash: String,
}

#[derive(Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
pub struct RawRoute {
    path: Option<String>,
    path_prefix: Option<String>,
    method: Option<String>,
    headers: Pairs,
    query: Pairs,
    basic_auth: Option<Basic>,
    forward_auth: Option<String>,
    rewrite: Option<String>,
    strip_prefix: bool,
    request_headers: Pairs,
    response_headers: Pairs,
    remove_request_headers: Vec<String>,
    remove_response_headers: Vec<String>,
    respond: Option<Fixed>,
    redirect: Option<String>,
    proxy: Option<String>,
    upstream: Option<String>,
    files: Option<files::Config>,
}

enum Action {
    Fixed(u16, Bytes),
    Redirect(HeaderValue),
    Proxy(Arc<proxy::Pool>),
    Files(files::Files),
}

enum Auth {
    Basic(Basic),
    Forward(Arc<proxy::Pool>, Uri),
}

struct Edits {
    set: Headers,
    remove: Vec<HeaderName>,
}

fn parse_headers(values: Pairs) -> Result<Headers, String> {
    let mut seen = std::collections::HashSet::new();
    values
        .into_iter()
        .map(|(k, v)| {
            let name = HeaderName::try_from(k).map_err(|_| "invalid header name, try x-demo")?;
            if !seen.insert(name.clone()) {
                return Err("duplicate header name, use one casing".into());
            }
            Ok((
                name,
                HeaderValue::try_from(v).map_err(|_| "invalid header value, try a single line")?,
            ))
        })
        .collect()
}

impl Edits {
    fn new(set: Pairs, remove: Vec<String>) -> Result<Self, String> {
        let set = parse_headers(set)?;
        let remove = remove
            .into_iter()
            .map(HeaderName::try_from)
            .collect::<Result<Vec<_>, _>>()
            .map_err(|_| "invalid header name, try x-demo")?;
        if set.iter().any(|(name, _)| remove.contains(name)) {
            return Err("choose either set or remove for each header".into());
        }
        for k in set.iter().map(|p| &p.0).chain(remove.iter()) {
            if matches!(
                k.as_str(),
                "host"
                    | "connection"
                    | "content-length"
                    | "transfer-encoding"
                    | "trailer"
                    | "upgrade"
                    | "te"
                    | "keep-alive"
                    | "proxy-connection"
                    | "alt-svc"
                    | "content-range"
                    | "content-encoding"
            ) {
                return Err("cannot edit routing, framing or transport headers, try x-demo".into());
            }
        }
        Ok(Self { set, remove })
    }
    fn conflicts(&self, headers: &HeaderMap) -> bool {
        // Reject a request that would cause proxy hop filtering to erase a trusted edit.
        !self.set.is_empty()
            && headers
                .get_all(CONNECTION)
                .iter()
                .flat_map(|v| v.as_bytes().split(|b| *b == b','))
                .any(|key| {
                    self.set
                        .iter()
                        .any(|(name, _)| key.trim_ascii().eq_ignore_ascii_case(name.as_ref()))
                })
    }

    fn apply(&self, headers: &mut HeaderMap) {
        for name in &self.remove {
            headers.remove(name);
        }
        for (name, value) in &self.set {
            headers.insert(name, value.clone());
        }
    }
}

pub struct Route {
    path: Option<String>,
    prefix: Option<String>,
    method: Option<Method>,
    headers: Headers,
    query: Pairs,
    auth: Option<Auth>,
    rewrite: Option<String>,
    strip: bool,
    before: Edits,
    after: Edits,
    action: Action,
}

fn new_pool(
    url: String,
    base: &Path,
    pools: &mut Vec<Arc<proxy::Pool>>,
) -> Result<Arc<proxy::Pool>, String> {
    let pool = Arc::new(proxy::Config::single(url).prepare(base)?);
    pools.push(pool.clone());
    Ok(pool)
}

impl RawRoute {
    pub fn single(url: String) -> Self {
        Self {
            proxy: Some(url),
            ..Default::default()
        }
    }
    pub fn compile(
        self,
        base: &Path,
        named: &HashMap<String, Arc<proxy::Pool>>,
        pools: &mut Vec<Arc<proxy::Pool>>,
        last: bool,
    ) -> Result<Route, String> {
        if self.path.is_some() && self.path_prefix.is_some() {
            return Err("choose path or path_prefix, e.g. path_prefix = \"/api\"".into());
        }
        if !last
            && self.path.is_none()
            && self.path_prefix.as_deref().is_none_or(|p| p == "/")
            && self.method.is_none()
            && self.headers.is_empty()
            && self.query.is_empty()
        {
            return Err("place the unconditional route last".into());
        }
        for path in self
            .path
            .iter()
            .chain(self.path_prefix.iter())
            .chain(self.rewrite.iter())
        {
            if path.contains(['?', '#', '%'])
                || safe_path(path).is_none()
                || path.parse::<http::uri::PathAndQuery>().is_err()
            {
                return Err("use an absolute URL path without query or escaping, e.g. /api".into());
            }
        }
        if self
            .path_prefix
            .as_ref()
            .is_some_and(|p| p != "/" && p.ends_with('/'))
            || self.strip_prefix && (self.path_prefix.is_none() || self.rewrite.is_some())
        {
            return Err(
                "strip_prefix requires path_prefix = \"/api\" and no rewrite or trailing slash"
                    .into(),
            );
        }
        let method = self
            .method
            .as_deref()
            .map(Method::try_from)
            .transpose()
            .map_err(|_| "invalid method, use GET")?;
        let auth = match (self.basic_auth, self.forward_auth) {
            (Some(b), None) => {
                let invalid = "basic_auth requires a user and Argon2id PHC hash (m=8192..65536, t=1..10, p=1..8)";
                let hash = PasswordHash::new(&b.hash).map_err(|_| invalid)?;
                let params = Params::try_from(&hash).map_err(|_| invalid)?;
                if b.user.is_empty()
                    || b.user.contains(':')
                    || hash.algorithm.as_str() != "argon2id"
                    || hash.hash.is_none()
                    || hash.salt.is_none()
                    || !(8192..=65536).contains(&params.m_cost())
                    || params.t_cost() > 10
                    || params.p_cost() > 8
                {
                    return Err(invalid.into());
                }
                Some(Auth::Basic(b))
            }
            (None, Some(url)) => {
                let invalid = "forward_auth expects a fixed URL, e.g. http://127.0.0.1:9000/auth";
                let uri = url.parse::<Uri>().map_err(|_| invalid)?;
                let scheme = uri
                    .scheme_str()
                    .filter(|s| matches!(*s, "http" | "https"))
                    .ok_or(invalid)?;
                let host = uri.authority().ok_or(invalid)?;
                let pool = new_pool(format!("{scheme}://{host}"), base, pools)?;
                Some(Auth::Forward(pool, uri))
            }
            (None, None) => None,
            _ => return Err("choose basic_auth or forward_auth".into()),
        };
        let action = match (
            self.respond,
            self.redirect,
            self.proxy,
            self.upstream,
            self.files,
        ) {
            (Some(r), None, None, None, None) => {
                if !(200..=599).contains(&r.status)
                    || (matches!(r.status, 204 | 205 | 304) && !r.body.is_empty())
                {
                    return Err("invalid respond status or forbidden body, try { status = 200, body = \"ok\" }".into());
                }
                Action::Fixed(r.status, r.body.into())
            }
            (None, Some(loc), None, None, None) => {
                let invalid = "redirect expects an absolute path or HTTP(S) URL, e.g. /login";
                let uri = loc.parse::<Uri>().map_err(|_| invalid)?;
                if !(loc.starts_with('/') && !loc.starts_with("//")
                    || matches!(uri.scheme_str(), Some("http" | "https")))
                {
                    return Err(invalid.into());
                }
                Action::Redirect(HeaderValue::try_from(loc).map_err(|_| invalid)?)
            }
            (None, None, Some(url), None, None) => Action::Proxy(new_pool(url, base, pools)?),
            (None, None, None, Some(name), None) => Action::Proxy(
                named
                    .get(&name)
                    .ok_or("unknown upstream, define [upstream.api] and use upstream = \"api\"")?
                    .clone(),
            ),
            (None, None, None, None, Some(config)) => Action::Files(config.prepare(base)?),
            _ => return Err("select exactly one action, e.g. respond = { status = 200 }".into()),
        };
        Ok(Route {
            path: self.path,
            prefix: self.path_prefix,
            method,
            headers: parse_headers(self.headers)?,
            query: self.query,
            rewrite: self.rewrite,
            strip: self.strip_prefix,
            before: Edits::new(self.request_headers, self.remove_request_headers)?,
            after: Edits::new(self.response_headers, self.remove_response_headers)?,
            auth,
            action,
        })
    }
}

// Match decoded segments, but retain original bytes when forwarding to the upstream.
pub(crate) fn safe_path(path: &str) -> Option<Cow<'_, str>> {
    if !path.starts_with('/') || path.contains("//") {
        return None;
    }
    for (i, b) in path.bytes().enumerate() {
        if b == b'%' {
            let hex = path.get(i + 1..i + 3)?;
            if !hex.bytes().all(|c| c.is_ascii_hexdigit()) || hex.eq_ignore_ascii_case("2f") {
                return None;
            }
        }
    }
    let decoded = percent_decode_str(path).decode_utf8().ok()?;
    if decoded.contains('\\')
        || decoded.chars().any(char::is_control)
        || decoded.split('/').any(|s| matches!(s, "." | ".."))
    {
        return None;
    }
    Some(decoded)
}

impl Route {
    pub fn root(&self) -> Option<&Path> {
        if let Action::Files(f) = &self.action {
            Some(f.root())
        } else {
            None
        }
    }
    fn matches(&self, req: &Parts, path: &str) -> bool {
        self.path.as_ref().is_none_or(|p| p == path)
            && self.prefix.as_ref().is_none_or(|p| {
                p == "/"
                    || path
                        .strip_prefix(p)
                        .is_some_and(|s| s.is_empty() || s.starts_with('/'))
            })
            && self.method.as_ref().is_none_or(|m| m == req.method)
            && self
                .headers
                .iter()
                .all(|(k, v)| req.headers.get_all(k).iter().any(|h| h == v))
            && self.query.iter().all(|(k, v)| {
                form_urlencoded::parse(req.uri.query().unwrap_or("").as_bytes())
                    .any(|(a, b)| a == *k && b == *v)
            })
    }
    fn transform(&self, req: &mut Parts) -> Result<(), ()> {
        self.before.apply(&mut req.headers);
        let path = if let Some(path) = &self.rewrite {
            path.as_str()
        } else if self.strip && self.prefix.as_deref() != Some("/") {
            let count = self.prefix.as_ref().unwrap().matches('/').count();
            req.uri
                .path()
                .match_indices('/')
                .nth(count)
                .map_or("/", |(i, _)| &req.uri.path()[i..])
        } else {
            return Ok(());
        };
        let target = match req.uri.query() {
            Some(q) => format!("{path}?{q}"),
            None => path.to_string(),
        };
        let mut parts = std::mem::take(&mut req.uri).into_parts();
        parts.path_and_query =
            Some(http::uri::PathAndQuery::from_maybe_shared(target).map_err(|_| ())?);
        req.uri = Uri::from_parts(parts).map_err(|_| ())?;
        Ok(())
    }
    async fn handle(
        &self,
        mut req: Parts,
        body: Body,
        peer: SocketAddr,
        tls: bool,
        compress: bool,
    ) -> Response<Body> {
        if self.before.conflicts(&req.headers) {
            return reply(400, "");
        }
        if let Some(auth) = &self.auth
            && let Err(res) = auth.verify(&mut req, peer, tls).await
        {
            return res;
        }
        if self.transform(&mut req).is_err() {
            return reply(414, "");
        }
        let mut res = match &self.action {
            Action::Fixed(code, data) => reply(*code, data.clone()),
            Action::Redirect(location) => {
                let mut res = reply(308, "");
                res.headers_mut().insert(LOCATION, location.clone());
                res
            }
            Action::Files(files) => files.serve(&req, compress).await,
            Action::Proxy(pool) => {
                let meta = compress.then(|| {
                    let (mut meta, _) = Request::new(()).into_parts();
                    meta.method = req.method.clone();
                    for key in [ACCEPT_ENCODING, RANGE, CACHE_CONTROL, IF_NONE_MATCH] {
                        for v in req.headers.get_all(&key) {
                            meta.headers.append(&key, v.clone());
                        }
                    }
                    meta
                });
                let mut res = pool.send(Request::from_parts(req, body), peer, tls).await;
                self.after.apply(res.headers_mut());
                return if let Some(meta) = meta {
                    files::compress(&meta, res)
                } else {
                    res
                };
            }
        };
        self.after.apply(res.headers_mut());
        if compress && !matches!(self.action, Action::Files(_)) {
            files::compress(&req, res)
        } else {
            res
        }
    }
}

impl Auth {
    async fn verify(
        &self,
        req: &mut Parts,
        peer: SocketAddr,
        tls: bool,
    ) -> Result<(), Response<Body>> {
        match self {
            Self::Basic(basic) => {
                static AUTH_JOBS: Semaphore = Semaphore::const_new(2);
                let credentials = req.headers.remove(AUTHORIZATION).and_then(|value| {
                    let (scheme, data) = value.to_str().ok()?.split_once(' ')?;
                    if !scheme.eq_ignore_ascii_case("basic") || data.len() > 4096 {
                        return None;
                    }
                    STANDARD.decode(data).ok()
                });
                if let Some(bytes) = credentials
                    && let Some(i) = bytes.iter().position(|b| *b == b':')
                {
                    let permit = AUTH_JOBS.try_acquire().map_err(|_| reply(503, ""))?;
                    let same = &bytes[..i] == basic.user.as_bytes();
                    let hash = basic.hash.clone();
                    let valid = tokio::task::spawn_blocking(move || {
                        let _permit = permit;
                        let parsed = PasswordHash::new(&hash).unwrap();
                        Argon2::default()
                            .verify_password(&bytes[i + 1..], &parsed)
                            .is_ok()
                    })
                    .await
                    .unwrap_or(false);
                    if same && valid {
                        return Ok(());
                    }
                }
                let mut res = reply(401, "");
                res.headers_mut().insert(
                    WWW_AUTHENTICATE,
                    HeaderValue::from_static("Basic realm=\"kubio\""),
                );
                Err(res)
            }
            Self::Forward(pool, url) => {
                let mut auth = Request::new(full(""));
                // The configured pool supplies the destination, while X-Forwarded-Host
                // must identify the protected site, not the authentication service.
                let mut parts = req.uri.clone().into_parts();
                parts.path_and_query = url.path_and_query().cloned();
                *auth.uri_mut() = Uri::from_parts(parts).map_err(|_| reply(400, ""))?;
                for key in [HOST, AUTHORIZATION, COOKIE] {
                    for v in req.headers.get_all(&key) {
                        auth.headers_mut().append(&key, v.clone());
                    }
                }
                auth.headers_mut().insert(
                    "x-forwarded-method",
                    HeaderValue::try_from(req.method.as_str()).unwrap(),
                );
                if let Some(path) = req.uri.path_and_query() {
                    auth.headers_mut().insert(
                        "x-forwarded-uri",
                        HeaderValue::try_from(path.as_str()).map_err(|_| reply(400, ""))?,
                    );
                }
                let res = pool.send_auth(auth, peer, tls).await;
                if res.status().is_success() {
                    Ok(())
                } else {
                    Err(res)
                }
            }
        }
    }
}

pub async fn dispatch(
    site: &Site,
    req: Request<Body>,
    peer: SocketAddr,
    tls: bool,
) -> Response<Body> {
    let (parts, body) = req.into_parts();
    let route = safe_path(parts.uri.path())
        .and_then(|path| site.routes.iter().find(|r| r.matches(&parts, &path)));
    let mut res = match route {
        None => reply(404, ""),
        Some(r) => r.handle(parts, body, peer, tls, site.compress).await,
    };
    if let Some(page) = site.errors.get(&res.status().as_u16()) {
        let mut custom = reply(res.status().as_u16(), page.clone());
        for name in [WWW_AUTHENTICATE, ALLOW, CONTENT_RANGE, RETRY_AFTER] {
            if let Some(value) = res.headers_mut().remove(&name) {
                custom.headers_mut().insert(name, value);
            }
        }
        res = custom;
    }
    res
}
