use crate::{Body, config::Site, files, proxy, reply};
mod basic;
mod forward;
pub(crate) use basic::{Identity, USER_HEADER, auth_jobs_active};
use bytes::Bytes;
pub(crate) use forward::Verified;
use http::{
    HeaderMap, HeaderName, HeaderValue, Method, Request, Response, Uri, header::*, request::Parts,
};
use http_body_util::BodyExt;
use percent_encoding::percent_decode_str;
use serde::Deserialize;
use std::{borrow::Cow, collections::HashMap, net::SocketAddr, path::Path, sync::Arc};
use toml::Spanned;

type Pairs = HashMap<String, String>;
// Some HTTP-to-application gateways canonicalize both '-' and '_' to '_'.
// All callers pass an ASCII-lowercased field name.
pub(crate) fn identity_field(name: &str) -> bool {
    matches!(
        name,
        USER_HEADER | "x_authenticated_user" | "x-authenticated_user" | "x_authenticated-user"
    )
}

type Headers = Vec<(HeaderName, HeaderValue)>;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Fixed {
    status: u16,
    #[serde(default)]
    body: String,
}

#[derive(Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
pub struct RawRoute {
    path: Option<String>,
    path_prefix: Option<String>,
    descendants_only: bool,
    path_ascii_case_insensitive: bool,
    preserve_host: bool,
    strict_query: bool,
    rewrite_before_auth: bool,
    rewrite_query: Option<String>,
    redirect_status: Option<u16>,
    preserve_query: bool,
    append_response_headers: HashMap<String, Vec<String>>,
    errors: Pairs,
    method: Option<String>,
    headers: Pairs,
    query: Pairs,
    basic_auth: Option<Spanned<basic::Config>>,
    forward_auth: Option<Spanned<forward::Setting>>,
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

// Distinguish a mapped file error from, for example, authentication
// failing before the file handler ran. Only mapped errors carry this marker.
#[derive(Clone, Copy)]
struct FileError;

enum Action {
    Fixed(u16, Bytes),
    Redirect(HeaderValue, u16, bool),
    Proxy(Arc<proxy::Pool>),
    Files(files::Files, HashMap<u16, Bytes>),
}

enum Auth {
    Basic(Box<basic::Policy>),
    Forward(Arc<proxy::Pool>, Uri),
    Session(Box<forward::Policy>),
}

struct Edits {
    set: Headers,
    remove: Vec<HeaderName>,
    append: Headers,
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
        if set.iter().any(|(k, _)| identity_field(k.as_str())) {
            return Err("X-Authenticated-User is reserved for basic_auth.user_header".into());
        }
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
        Ok(Self {
            set,
            remove,
            append: Vec::new(),
        })
    }

    // Only fields with well-defined repeated-value semantics. Do not append
    // framing, policy or routing fields via this API.
    fn with_appends(mut self, additions: HashMap<String, Vec<String>>) -> Result<Self, String> {
        let mut names = std::collections::HashSet::new();
        for (key, values) in additions {
            let invalid = "append_response_headers expects unique Set-Cookie or Link arrays (1..=32 values), without set/remove for the same field";
            let name = HeaderName::try_from(key).map_err(|_| invalid)?;
            if !matches!(name, SET_COOKIE | LINK)
                || !names.insert(name.clone())
                || values.is_empty()
                || values.len() > 32
                || self.set.iter().any(|(n, _)| n == name)
                || self.remove.contains(&name)
            {
                return Err(invalid.into());
            }
            for value in values {
                self.append.push((
                    name.clone(),
                    HeaderValue::try_from(value)
                        .map_err(|_| "append_response_headers requires single-line values")?,
                ));
            }
        }
        Ok(self)
    }
    fn is_empty(&self) -> bool {
        self.set.is_empty() && self.remove.is_empty() && self.append.is_empty()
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
        for (name, value) in &self.append {
            headers.append(name, value.clone());
        }
    }
}

enum Rewrite {
    Keep,
    Replace(http::uri::PathAndQuery, bool),
    Strip(usize),
}

pub struct Route {
    path: Option<String>,
    prefix: Option<String>,
    descendants_only: bool,
    path_ascii_case_insensitive: bool,
    preserve_host: bool,
    method: Option<Method>,
    headers: Headers,
    query: Pairs,
    strict_query: bool,
    auth: Option<Auth>,
    rewrite: Rewrite,
    rewrite_before_auth: bool,
    plain_proxy: bool,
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
    pub fn uses_session(&self) -> bool {
        matches!(
            self.forward_auth.as_ref().map(Spanned::get_ref),
            Some(forward::Setting::Session(_))
        )
    }

    pub fn listed_accounts(&self) -> Option<usize> {
        self.basic_auth.as_ref()?.get_ref().list_len()
    }

    pub fn compile(
        mut self,
        base: &Path,
        named: &HashMap<String, Arc<proxy::Pool>>,
        pools: &mut Vec<Arc<proxy::Pool>>,
        last: bool,
    ) -> Result<Route, (Option<usize>, String)> {
        let policy = self
            .basic_auth
            .take()
            .map(basic::Config::prepare)
            .transpose()
            .map_err(|(pos, message)| (Some(pos), message))?;
        let pos = self.forward_auth.as_ref().map(|a| a.span().start);
        self.build(base, named, pools, last, policy)
            .map_err(|e| (pos, e))
    }

    fn build(
        self,
        base: &Path,
        named: &HashMap<String, Arc<proxy::Pool>>,
        pools: &mut Vec<Arc<proxy::Pool>>,
        last: bool,
        policy: Option<basic::Policy>,
    ) -> Result<Route, String> {
        if self.descendants_only && self.path_prefix.as_deref().is_none_or(|p| p == "/") {
            return Err("descendants_only needs a non-root path_prefix, e.g. /api".into());
        }
        if self.path_ascii_case_insensitive && self.path.is_none() && self.path_prefix.is_none() {
            return Err("path_ascii_case_insensitive needs path or path_prefix, e.g. /api".into());
        }
        if self.strict_query && self.query.is_empty() {
            return Err("strict_query requires at least one query condition".into());
        }
        if self.rewrite_query.is_some()
            && (self.rewrite.is_none() || (self.proxy.is_none() && self.upstream.is_none()))
        {
            return Err(
                "rewrite_query needs proxy or upstream and rewrite, e.g. rewrite = \"/target\""
                    .into(),
            );
        }
        if self.redirect.is_none() && (self.redirect_status.is_some() || self.preserve_query) {
            return Err("redirect_status and preserve_query require redirect, e.g. /new".into());
        }
        if !self.errors.is_empty() && self.files.is_none() {
            return Err(
                "route.errors applies only to files; use site.errors for a site-wide error page"
                    .into(),
            );
        }
        if self.files.as_ref().is_some_and(|f| f.canonical_uris)
            && (self.rewrite.is_some() || self.strip_prefix)
        {
            return Err("files.canonical_uris needs an unchanged public path; remove rewrite and strip_prefix".into());
        }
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
        let auth = match (policy, self.forward_auth.map(Spanned::into_inner)) {
            (Some(b), None) => Some(Auth::Basic(Box::new(b))),
            (None, Some(forward::Setting::Session(cfg))) => {
                Some(Auth::Session(Box::new(cfg.prepare(base, pools)?)))
            }
            (None, Some(forward::Setting::Legacy(url))) => {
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
                let status = self.redirect_status.unwrap_or(308);
                if !matches!(status, 301 | 302 | 303 | 307 | 308) {
                    return Err("redirect_status expects 301, 302, 303, 307 or 308".into());
                }
                if self.preserve_query && loc.contains(['?', '#']) {
                    return Err(
                        "preserve_query requires a redirect without query or fragment, e.g. /new"
                            .into(),
                    );
                }
                Action::Redirect(
                    HeaderValue::try_from(loc).map_err(|_| invalid)?,
                    status,
                    self.preserve_query,
                )
            }
            (None, None, Some(url), None, None) => Action::Proxy(new_pool(url, base, pools)?),
            (None, None, None, Some(name), None) => Action::Proxy(
                named
                    .get(&name)
                    .ok_or("unknown upstream, define [upstream.api] and use upstream = \"api\"")?
                    .clone(),
            ),
            (None, None, None, None, Some(config)) => {
                let mut pages = HashMap::new();
                for (key, value) in self.errors {
                    let status = key
                        .parse::<u16>()
                        .ok()
                        .filter(|n| key.len() == 3 && (400..600).contains(n))
                        .ok_or("route.errors needs an HTTP error, e.g. { 404 = \"missing\" }")?;
                    pages.insert(status, Bytes::from(value));
                }
                Action::Files(config.prepare(base)?, pages)
            }
            _ => return Err("select exactly one action, e.g. respond = { status = 200 }".into()),
        };
        let rewrite = match self.rewrite {
            Some(mut path) => {
                let preserve = self.rewrite_query.is_none();
                if let Some(q) = self.rewrite_query
                    && !q.is_empty()
                {
                    let invalid = "rewrite_query expects an encoded query such as a=1&b=2, or an empty string to remove it";
                    if !q.is_ascii()
                        || q.bytes().any(|b| b.is_ascii_control())
                        || q.starts_with('?')
                        || q.contains(['#', '\\', ' '])
                        || q.match_indices('%').any(|(i, _)| {
                            q.get(i + 1..i + 3)
                                .is_none_or(|x| !x.bytes().all(|c| c.is_ascii_hexdigit()))
                        })
                    {
                        return Err(invalid.into());
                    }
                    path.push('?');
                    path.push_str(&q);
                }
                Rewrite::Replace(
                    path.parse().map_err(|_| "invalid rewrite_query, try a=1")?,
                    preserve,
                )
            }
            None if self.strip_prefix && self.path_prefix.as_deref() != Some("/") => {
                Rewrite::Strip(self.path_prefix.as_ref().unwrap().matches('/').count())
            }
            None => Rewrite::Keep,
        };
        if self.preserve_host && !matches!(&action,Action::Proxy(pool) if pool.all_http1()) {
            return Err("preserve_host requires plain HTTP/1.1 proxy targets; use default Host with TLS or h2c".into());
        }
        let before = Edits::new(self.request_headers, self.remove_request_headers)?;
        let after = Edits::new(self.response_headers, self.remove_response_headers)?
            .with_appends(self.append_response_headers)?;
        if self.rewrite_before_auth
            && (!matches!(auth, Some(Auth::Session(_))) || matches!(rewrite, Rewrite::Keep))
        {
            return Err(
                "rewrite_before_auth requires a forward_auth table and rewrite or strip_prefix"
                    .into(),
            );
        }
        if matches!(&auth, Some(Auth::Session(_)))
            && (!matches!(action, Action::Proxy(_))
                || before
                    .set
                    .iter()
                    .any(|(name, _)| matches!(*name, AUTHORIZATION | COOKIE)))
        {
            return Err("forward_auth table requires a proxy without credential edits".into());
        }
        if let Some(Auth::Basic(basic)) = &auth {
            if before.set.iter().any(|(k, _)| k == AUTHORIZATION) {
                return Err("request_headers cannot set Authorization after basic_auth".into());
            }
            if basic.send_id
                && (!matches!(action, Action::Proxy(_))
                    || before.remove.iter().any(|k| k == USER_HEADER))
            {
                return Err(
                    "basic_auth.user_header needs a proxy without a conflicting header removal"
                        .into(),
                );
            }
        }
        if self
            .headers
            .keys()
            .any(|name| identity_field(&name.to_ascii_lowercase()))
        {
            return Err("cannot match on client-supplied X-Authenticated-User".into());
        }
        let plain_proxy = !self.preserve_host
            && auth.is_none()
            && matches!(rewrite, Rewrite::Keep)
            && before.is_empty()
            && after.is_empty();
        Ok(Route {
            path: self.path,
            prefix: self.path_prefix,
            descendants_only: self.descendants_only,
            path_ascii_case_insensitive: self.path_ascii_case_insensitive,
            preserve_host: self.preserve_host,
            method,
            headers: parse_headers(self.headers)?,
            query: self.query,
            strict_query: self.strict_query,
            rewrite,
            rewrite_before_auth: self.rewrite_before_auth,
            plain_proxy,
            before,
            after,
            auth,
            action,
        })
    }
}

// Match decoded segments, but retain original bytes when forwarding to the upstream.
pub(crate) fn safe_path(path: &str) -> Option<Cow<'_, str>> {
    if !path.starts_with('/') {
        return None;
    }
    // A plain path can borrow its input. Escapes and non-ASCII code points
    // still require the full decoder, including encoded dot and slash checks.
    let mut start = 1;
    for (i, b) in path.bytes().enumerate().skip(1) {
        if b == b'%' || !b.is_ascii() {
            return decoded_path(path);
        }
        if b == b'/' {
            if matches!(&path[start..i], "" | "." | "..") {
                return None;
            }
            start = i + 1;
        } else if b == b'\\' || b.is_ascii_control() {
            return None;
        }
    }
    (!matches!(&path[start..], "." | "..")).then_some(Cow::Borrowed(path))
}

fn valid_query(query: &str) -> bool {
    !query.contains(';')
        && query.match_indices('%').all(|(offset, _)| {
            query
                .get(offset + 1..offset + 3)
                .is_some_and(|hex| hex.bytes().all(|b| b.is_ascii_hexdigit()))
        })
}

fn decoded_path(path: &str) -> Option<Cow<'_, str>> {
    if path.contains("//") {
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
        if let Action::Files(f, _) = &self.action {
            Some(f.root())
        } else {
            None
        }
    }
    fn matches(&self, req: &Request<Body>, path: &str) -> bool {
        let equal = |left: &str, right: &str| {
            if self.path_ascii_case_insensitive {
                left.eq_ignore_ascii_case(right)
            } else {
                left == right
            }
        };
        self.path.as_ref().is_none_or(|p| equal(p, path))
            && self.prefix.as_ref().is_none_or(|p| {
                p == "/"
                    || (path.get(..p.len()).is_some_and(|head| equal(head, p))
                        && (path.as_bytes().get(p.len()) == Some(&b'/')
                            || (!self.descendants_only && path.len() == p.len())))
            })
            && self.method.as_ref().is_none_or(|m| m == req.method())
            && self
                .headers
                .iter()
                .all(|(k, v)| req.headers().get_all(k).iter().any(|h| h == v))
            // Caddy's MatchQuery treats any Go ParseQuery error as a
            // non-match, even if a different key matched. Opt in only.
            && (!self.strict_query || req.uri().query().is_none_or(valid_query))
            && self.query.iter().all(|(k, v)| {
                form_urlencoded::parse(req.uri().query().unwrap_or("").as_bytes())
                    .any(|(a, b)| a == *k && b == *v)
            })
    }
    fn transform_uri(&self, req: &mut Parts) -> Result<(), ()> {
        let target = match &self.rewrite {
            Rewrite::Keep => return Ok(()),
            Rewrite::Replace(path, false) => path.clone(),
            Rewrite::Replace(path, true) => match req.uri.query() {
                None => path.clone(),
                Some(q) => http::uri::PathAndQuery::from_maybe_shared(Bytes::from(format!(
                    "{}?{q}",
                    path.as_str()
                )))
                .map_err(|_| ())?,
            },
            Rewrite::Strip(count) => {
                // Strip decoded segment count from the original encoded bytes.
                let path = req.uri.path();
                let rest = path
                    .match_indices('/')
                    .nth(*count)
                    .map_or("/", |(i, _)| &path[i..]);
                match req.uri.query() {
                    Some(q) => http::uri::PathAndQuery::from_maybe_shared(Bytes::from(format!(
                        "{rest}?{q}"
                    ))),
                    None => rest.parse(),
                }
                .map_err(|_| ())?
            }
        };
        let mut parts = std::mem::take(&mut req.uri).into_parts();
        parts.path_and_query = Some(target);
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
        // Match exactly once, before either stage. Only the URI may move
        // before verification. Header edits always follow approval.
        if self.rewrite_before_auth && self.transform_uri(&mut req).is_err() {
            return reply(414, "");
        }
        if let Some(auth) = &self.auth
            && let Err(res) = auth.verify(&mut req, peer, tls).await
        {
            return res;
        }
        self.before.apply(&mut req.headers);
        if !self.rewrite_before_auth && self.transform_uri(&mut req).is_err() {
            return reply(414, "");
        }
        let mut res = match &self.action {
            Action::Fixed(code, data) => reply(*code, data.clone()),
            Action::Redirect(location, code, preserve) => {
                let mut res = reply(*code, "");
                let location = if *preserve && let Some(query) = req.uri.query() {
                    let mut bytes = location.as_bytes().to_vec();
                    bytes.push(b'?');
                    bytes.extend_from_slice(query.as_bytes());
                    let Ok(target) = HeaderValue::try_from(bytes) else {
                        return reply(400, "");
                    };
                    target
                } else {
                    location.clone()
                };
                res.headers_mut().insert(LOCATION, location);
                res
            }
            Action::Files(files, pages) => {
                let mut res = files.serve(&req, compress).await;
                if let Some(page) = pages.get(&res.status().as_u16()) {
                    res = error_page(res, page);
                    res.extensions_mut().insert(FileError);
                }
                res
            }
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
                let mut res = pool
                    .send(
                        Request::from_parts(req, body),
                        peer,
                        tls,
                        self.preserve_host,
                    )
                    .await;
                self.after.apply(res.headers_mut());
                return if let Some(meta) = meta {
                    files::compress(&meta, res)
                } else {
                    res
                };
            }
        };
        self.after.apply(res.headers_mut());
        if compress && !matches!(self.action, Action::Files(..)) {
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
            Self::Basic(basic) => basic.verify(req).await,
            Self::Session(policy) => policy.verify(req, peer, tls).await,
            Self::Forward(pool, url) => {
                let auth = forward::request(req, url.path_and_query().cloned())
                    .map_err(|status| reply(status, ""))?;
                let res = pool.send_auth(auth, peer, tls, false).await;
                if res.status().is_success() {
                    Ok(())
                } else {
                    Err(res)
                }
            }
        }
    }
}

impl Route {
    pub fn check_identity_edits(&self) -> Result<(), &'static str> {
        if self
            .headers
            .iter()
            .chain(&self.before.set)
            .chain(&self.after.set)
            .map(|(key, _)| key)
            .chain(&self.before.remove)
            .chain(&self.after.remove)
            .any(|key| forward::reserved(key.as_str()))
        {
            return Err("forward_auth: identity fields are reserved on all branches of this site");
        }
        Ok(())
    }
}

pub async fn dispatch(
    site: &Site,
    req: Request<Body>,
    peer: SocketAddr,
    tls: bool,
) -> Response<Body> {
    let req = if site.session {
        let mut req = req;
        forward::scrub(req.headers_mut());
        req.map(|body| forward::Scoped(body).boxed_unsync())
    } else {
        req
    };
    let route = safe_path(req.uri().path())
        // A Unicode case mapping in the source proxy must never turn a
        // protected match into an unauthenticated ASCII fallback here.
        .filter(|path| !site.ascii_paths_only || path.is_ascii())
        .and_then(|path| site.routes.iter().find(|r| r.matches(&req, &path)));
    let mut res = match route {
        None => reply(404, ""),
        Some(r) => {
            if let Action::Proxy(pool) = &r.action
                && r.plain_proxy
                && !site.compress
            {
                pool.send(req, peer, tls, false).await
            } else {
                let (parts, body) = req.into_parts();
                r.handle(parts, body, peer, tls, site.compress).await
            }
        }
    };
    let status = res.status().as_u16();
    if let Some(page) = site.errors.get(&status)
        && res.extensions().get::<FileError>().is_none()
    {
        res = error_page(res, page);
    }
    if site.session {
        forward::scrub(res.headers_mut());
        res.map(|body| forward::Scoped(body).boxed_unsync())
    } else {
        res
    }
}

fn error_page(res: Response<Body>, page: &Bytes) -> Response<Body> {
    let mut custom = reply(res.status().as_u16(), page.clone());
    for name in [WWW_AUTHENTICATE, ALLOW, CONTENT_RANGE, RETRY_AFTER] {
        for value in res.headers().get_all(&name) {
            custom.headers_mut().append(&name, value.clone());
        }
    }
    custom
}

#[cfg(test)]
mod tests {
    use super::*;

    fn compile(raw: &str) -> Route {
        toml::from_str::<RawRoute>(raw)
            .unwrap()
            .compile(Path::new("."), &HashMap::new(), &mut vec![], true)
            .unwrap()
    }

    #[test]
    fn basic_auth_keeps_phc_cost_limits() {
        // A synthetic hash from the M22 site fixture. Only parse parameters here.
        let fixture = "$argon2id$v=19$m=8192,t=1,p=1$jx3MJpqPgMrMzJ3WKdBc9A$V4A6W4DyjnOmPf+5Wo9mo8qDMgXvofvBXF17NC6cX1o";
        let accepted = |hash: &str| {
            let cfg = format!("respond={{status=200}}\nbasic_auth={{user='reader',hash='{hash}'}}");
            toml::from_str::<RawRoute>(&cfg)
                .unwrap()
                .compile(Path::new("."), &HashMap::new(), &mut vec![], true)
                .is_ok()
        };
        assert!(accepted(fixture));
        assert!(accepted(&fixture.replace("8192,t=1,p=1", "65536,t=10,p=8")));
        for (field, replacement) in [
            ("argon2id", "argon2i"),
            ("8192", "8191"),
            ("8192", "65537"),
            ("t=1", "t=0"),
            ("t=1", "t=11"),
            ("p=1", "p=0"),
            ("p=1", "p=9"),
        ] {
            assert!(!accepted(&fixture.replace(field, replacement)));
        }
        assert!(!accepted(fixture.rsplit_once('$').unwrap().0));
    }

    #[test]
    fn prefix_mode_is_opt_in_and_keeps_raw_suffix() {
        let legacy = compile("path_prefix='/api'\nrespond={status=200}");
        let extended = compile(
            "path_prefix='/api'\nstrip_prefix=true\ndescendants_only=true\npath_ascii_case_insensitive=true\nrespond={status=200}",
        );
        let req = Request::builder()
            .uri("/%41PI/a%2Bb?a=%23&a=two")
            .body(crate::full(""))
            .unwrap();
        assert!(legacy.matches(&req, "/api"));
        assert!(!legacy.matches(&req, "/API/v"));
        for path in ["/api", "/apix", "/APIx/", "/a한/"] {
            assert!(!extended.matches(&req, path));
        }
        assert!(extended.matches(&req, "/Api/"));
        assert!(extended.matches(&req, &safe_path(req.uri().path()).unwrap()));
        let (mut parts, _) = req.into_parts();
        extended.transform_uri(&mut parts).unwrap();
        assert_eq!(parts.uri, "/a%2Bb?a=%23&a=two");
    }

    #[test]
    fn rewrite_keeps_replaces_or_removes_query() {
        for (setting, expected) in [
            ("", "/new?k=1&k=2"),
            ("rewrite_query='x=%23'", "/new?x=%23"),
            ("rewrite_query=''", "/new"),
        ] {
            let route = compile(&format!(
                "proxy='http://localhost:8100'\nrewrite='/new'\n{setting}"
            ));
            let (mut parts, _) = Request::builder()
                .uri("/old?k=1&k=2")
                .body(())
                .unwrap()
                .into_parts();
            route.transform_uri(&mut parts).unwrap();
            assert_eq!(parts.uri, expected);
        }
    }

    #[test]
    fn strict_query_applies_to_the_whole_input_without_reencoding() {
        let legacy = compile("query={view='a b'}\nrespond={status=200}");
        let strict = compile("strict_query=true\nquery={view='a b'}\nrespond={status=200}");
        for (tail, matches) in [
            ("&view=two&empty=&k=%3B", true),
            (";rest", false),
            ("%", false),
            ("%2", false),
            ("%2g", false),
        ] {
            let target = format!("/orders?view=1&view=a+b&q=1{tail}");
            let req = Request::builder()
                .uri(&target)
                .body(crate::full(""))
                .unwrap();
            assert!(legacy.matches(&req, "/orders"));
            assert_eq!(strict.matches(&req, "/orders"), matches);
            assert_eq!(req.uri().to_string(), target);
        }
    }

    #[test]
    fn session_rewrite_has_one_explicit_stage_and_keeps_authority() {
        let proxy = "proxy='http://localhost:8100'";
        let policy = "forward_auth={url='http://localhost:9100/verify',strip_credentials=true}";
        for before in [true, false] {
            let route = compile(&format!(
                "{proxy}\n{policy}\nrewrite_before_auth={before}\nrewrite='/target'"
            ));
            assert_eq!(route.rewrite_before_auth, before);
            assert!(!route.plain_proxy);
            let (mut req, _) = Request::builder()
                .uri("https://site.test/orders?x=1&x=2&k=&a=+%20")
                .body(())
                .unwrap()
                .into_parts();
            route.transform_uri(&mut req).unwrap();
            assert_eq!(req.uri, "https://site.test/target?x=1&x=2&k=&a=+%20");
        }
        for options in [
            "rewrite_before_auth=true\nrewrite='/target'".into(),
            format!("{policy}\nrewrite_before_auth=true"),
            "forward_auth='http://localhost:9100/verify'\nrewrite_before_auth=true\nrewrite='/target'".into(),
            format!("{policy}\nrewrite='/target'\nrequest_headers={{Cookie='invalid'}}"),
            format!("{policy}\nrewrite='/target'\nstrip_prefix=true\npath_prefix='/a'"),
            "strict_query=true".into(),
        ] {
            assert!(toml::from_str::<RawRoute>(&format!("{proxy}\n{options}"))
                .unwrap()
                .compile(Path::new("."), &HashMap::new(), &mut vec![], true)
                .is_err());
        }
    }

    #[test]
    fn repeated_headers_survive_changes() {
        let route = compile("respond={status=200}\nappend_response_headers={Link=['a','b']}");
        let mut res = reply(401, "");
        res.headers_mut()
            .append(LINK, HeaderValue::from_static("existing"));
        route.after.apply(res.headers_mut());
        assert_eq!(
            res.headers().get_all(LINK).iter().collect::<Vec<_>>(),
            ["existing", "a", "b"]
        );
        for value in ["Basic", "Bearer"] {
            res.headers_mut()
                .append(WWW_AUTHENTICATE, HeaderValue::from_static(value));
        }
        assert_eq!(
            error_page(res, &Bytes::new())
                .headers()
                .get_all(WWW_AUTHENTICATE)
                .iter()
                .count(),
            2
        );
    }

    #[test]
    fn borrowed_paths_agree_with_full_validation() {
        for left in ["", ".", "..", ".a", "abc", "%2e", "한글", "%", "a\\b"] {
            for right in ["", "a", ".", "..", "a/", "%2F", "%252F", "?", "\u{7f}", "é"] {
                for path in [format!("/{left}/{right}"), format!("/{left}{right}")] {
                    assert_eq!(safe_path(&path), decoded_path(&path), "{path:?}");
                }
            }
        }
        assert_eq!(safe_path("noslash"), None);
    }
}
