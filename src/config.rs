use crate::{
    proxy,
    route::{RawRoute, Route},
    tls,
};
use serde::Deserialize;
use std::{
    collections::{BTreeMap, HashMap},
    net::SocketAddr,
    path::Path,
    sync::Arc,
};
use toml::Spanned;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Raw {
    #[serde(default)]
    server: Settings,
    #[serde(default)]
    upstream: BTreeMap<String, Spanned<proxy::Config>>,
    site: Vec<Spanned<SiteConfig>>,
}

#[derive(Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Settings {
    http_listen: SocketAddr,
    https_listen: SocketAddr,
    http3: bool,
    access_log: bool,
    acme: tls::Options,
    certificate_alerts: tls::AlertPolicy,
    limits: Limits,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            http_listen: ([0, 0, 0, 0], 80).into(),
            https_listen: ([0, 0, 0, 0], 443).into(),
            http3: false,
            access_log: false,
            acme: Default::default(),
            certificate_alerts: Default::default(),
            limits: Default::default(),
        }
    }
}

#[derive(Clone, Copy, PartialEq, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Limits {
    pub connections: usize,
    pub requests: usize,
    pub streams: u32,
    pub header_bytes: usize,
    pub body_bytes: usize,
    pub header_timeout_s: u64,
    pub body_idle_s: u64,
    pub grace_s: u64,
    pub log_buffer: usize,
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            connections: 2048,
            requests: 2048,
            streams: 100,
            header_bytes: 32768,
            body_bytes: 256 * 1024 * 1024,
            header_timeout_s: 10,
            body_idle_s: 60,
            grace_s: 30,
            log_buffer: 1024,
        }
    }
}

impl Limits {
    fn validate(self) -> bool {
        (1..=1_000_000).contains(&self.connections)
            && (1..=1_000_000).contains(&self.requests)
            && (1..=4096).contains(&self.streams)
            && (8192..=1048576).contains(&self.header_bytes)
            && (1..=1 << 40).contains(&self.body_bytes)
            && (1..=65536).contains(&self.log_buffer)
            && [self.header_timeout_s, self.body_idle_s, self.grace_s]
                .iter()
                .all(|n| (1..=86400).contains(n))
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SiteConfig {
    host: String,
    #[serde(default)]
    tls: tls::Policy,
    #[serde(default)]
    http_exceptions: Vec<String>,
    #[serde(default)]
    compress: bool,
    #[serde(default)]
    errors: HashMap<String, String>,
    proxy: Option<String>,
    #[serde(default)]
    route: Vec<Spanned<RawRoute>>,
}

pub struct Site {
    pub tls: bool,
    pub exceptions: Vec<String>,
    pub compress: bool,
    pub errors: HashMap<u16, bytes::Bytes>,
    pub routes: Vec<Route>,
    pub ascii_paths_only: bool,
    pub session: bool,
}

pub struct Config {
    pub http: SocketAddr,
    pub https: Option<SocketAddr>,
    pub http3: bool,
    pub limits: Limits,
    pub access_log: bool,
    sites: HashMap<String, Site>,
    pub pool_names: Vec<String>,
    pub pools: Vec<Arc<proxy::Pool>>,
    pub plan: Option<tls::Plan>,
    pub site_names: Vec<String>,
    pub certificate_alerts: tls::AlertPolicy,
}

pub fn domain(host: &str) -> bool {
    !host.is_empty()
        && host.len() <= 253
        && (host.parse::<std::net::IpAddr>().is_ok()
            || host.split('.').all(|s| {
                !s.is_empty()
                    && s.len() <= 63
                    && !s.starts_with('-')
                    && !s.ends_with('-')
                    && s.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-')
            }))
}

impl Config {
    // Only exact, validated, lowercase DNS or IPv4 keys prove the request
    // is already canonical. Wildcards and bare IPv6 are not valid Host forms.
    pub fn canonical_site(&self, host: &str) -> Option<(&str, &Site)> {
        if host.starts_with("*.") || host.contains(':') {
            return None;
        }
        self.sites
            .get_key_value(host)
            .map(|(name, site)| (name.as_str(), site))
    }

    pub fn site(&self, host: &str) -> Option<&Site> {
        self.sites.get(host).or_else(|| {
            let (_, suffix) = host.split_once('.')?;
            self.sites.get(&format!("*.{suffix}"))
        })
    }
}

pub fn load(file: &Path) -> Result<Config, String> {
    let source = std::fs::read_to_string(file).map_err(|e| format!("{}: {e}", file.display()))?;
    let base = file.parent().unwrap_or(Path::new("."));
    let err = |pos: usize, message: &str| {
        let before = &source[..source.floor_char_boundary(pos.min(source.len()))];
        let line = before.bytes().filter(|b| *b == b'\n').count() + 1;
        let col = before.rsplit('\n').next().unwrap_or("").chars().count() + 1;
        format!("{}:{line}:{col}: {message}", file.display())
    };
    let raw: Raw = toml::from_str(&source).map_err(|e| {
        let at = e.span().map_or(0, |r| r.start);
        // Never echo parser input. An invalid key itself can be a credential.
        let before = source.get(..at).unwrap_or("");
        let start = before.rfind('\n').map_or(0, |i| i + 1);
        let line = source[start..].lines().next().unwrap_or("");
        let key = line
            .split_once('=')
            .map(|(key, _)| key.trim())
            .filter(|key| {
                matches!(
                    *key,
                    "tls"
                        | "http_listen"
                        | "https_listen"
                        | "http3"
                        | "access_log"
                        | "compress"
                        | "strip_prefix"
                        | "basic_auth"
                        | "forward_auth"
                        | "url"
                        | "strip_credentials"
                        | "copy_headers"
                        | "timeout_ms"
                        | "max_in_flight"
                        | "algorithm"
                        | "user_header"
                        | "realm"
                        | "users"
                        | "user"
                        | "hash"
                        | "health_path"
                        | "health_timeout_ms"
                        | "health_interval_ms"
                        | "health_headers"
                        | "health_counting"
                        | "health_status"
                        | "health_fails"
                        | "health_passes"
                        | "health_method"
                        | "certificate_alerts"
                        | "warning_seconds"
                        | "critical_seconds"
                        | "initial_grace_seconds"
                )
            })
            .unwrap_or("config");
        let msg = e.message();
        let kind = if msg.starts_with("unknown field") {
            "unknown field"
        } else if msg.starts_with("duplicate") {
            "duplicate field"
        } else if msg.starts_with("missing field") {
            msg.split('\n').next().unwrap_or("missing field")
        } else {
            "invalid type or TOML syntax"
        };
        let hint = match key {
            "tls" => r#"tls = "off" or tls = { cert = "chain.pem", key = "key.pem" }"#,
            "http_listen" | "https_listen" => r#"use an IP and port such as "127.0.0.1:8080""#,
            "http3" | "access_log" | "compress" | "strip_prefix" => "use true or false",
            _ => r#"check keys and types, e.g. [[site]] with host = "localhost""#,
        };
        err(at, &format!("{kind} ({key}), {hint}"))
    })?;
    let start = source.find("[server").unwrap_or(0);
    let s = raw.server;
    s.certificate_alerts.validate().map_err(|e| {
        err(
            source.find("[server.certificate_alerts]").unwrap_or(start),
            e,
        )
    })?;
    if !s.limits.validate() {
        return Err(err(
            start,
            "server.limits out of range, try connections = 2048 and header_bytes = 32768 (see docs/config.md)",
        ));
    }
    if raw.site.is_empty() {
        return Err(err(
            0,
            "site is empty, add [[site]] with host = \"localhost\"",
        ));
    }
    if s.http3 && !cfg!(feature = "http3") {
        return Err(err(
            start,
            "server.http3 requires the http3 build feature, set http3 = false",
        ));
    }
    let mut named = HashMap::new();
    let mut pools = Vec::new();
    let pool_names = raw.upstream.keys().cloned().collect();
    for (name, up) in raw.upstream {
        let pos = up.span().start;
        let pool = up.into_inner().prepare(base).map_err(|e| {
            err(
                pos,
                &format!("upstream: {e} (e.g. targets = [\"http://127.0.0.1:9001\"])"),
            )
        })?;
        let pool = Arc::new(pool);
        pools.push(pool.clone());
        named.insert(name, pool);
    }
    let mut sites = HashMap::new();
    let mut policies = Vec::new();
    let mut roots = Vec::new();
    let mut listed_accounts = 0usize;
    for site in raw.site {
        let pos = site.span().start;
        let site = site.into_inner();
        let host = site
            .host
            .strip_suffix('.')
            .unwrap_or(&site.host)
            .to_ascii_lowercase();
        if !domain(host.strip_prefix("*.").unwrap_or(&host)) || sites.contains_key(&host) {
            return Err(err(
                pos,
                "invalid or duplicate site.host, use a unique DNS name such as localhost",
            ));
        }
        let tls = site.tls.enabled();
        policies.push((host.clone(), site.tls));
        if !site.http_exceptions.is_empty()
            && (!tls
                || site.http_exceptions.iter().any(|s| {
                    s.contains(['?', '#'])
                        || crate::route::safe_path(s).is_none()
                        || s.parse::<http::uri::PathAndQuery>().is_err()
                }))
        {
            return Err(err(
                pos,
                "site.http_exceptions requires TLS and exact paths, e.g. [\"/healthz\"]",
            ));
        }
        let mut errors = HashMap::new();
        for (key, value) in site.errors {
            let Some(status) = key
                .parse::<u16>()
                .ok()
                .filter(|n| key.len() == 3 && (400..600).contains(n))
            else {
                return Err(err(
                    pos,
                    "site.errors requires HTTP errors, e.g. { 404 = \"missing\" }",
                ));
            };
            errors.insert(status, value.into());
        }
        let mut specs = site.route;
        if let Some(url) = site.proxy {
            if !specs.is_empty() {
                return Err(err(
                    pos,
                    "site.proxy conflicts with site.route, use only one",
                ));
            }
            specs.push(Spanned::new(pos..pos, RawRoute::single(url)));
        }
        if specs.is_empty() {
            return Err(err(
                pos,
                "site.route required, add [[site.route]] and respond = { status = 200, body = \"ok\" }",
            ));
        }
        let last = specs.len() - 1;
        let mut routes = Vec::new();
        let session = specs.iter().any(|spec| spec.get_ref().uses_session());
        let mut ascii_paths_only = session && last > 0;
        for (i, spec) in specs.into_iter().enumerate() {
            let at = spec.span().start;
            let spec = spec.into_inner();
            if spec.uses_session() && (!tls || !site.http_exceptions.is_empty()) {
                return Err(err(
                    at,
                    "forward_auth table requires TLS without http_exceptions",
                ));
            }
            if let Some(count) = spec.listed_accounts() {
                if !tls || !site.http_exceptions.is_empty() {
                    return Err(err(
                        at,
                        "basic_auth.users requires TLS without http_exceptions",
                    ));
                }
                listed_accounts = listed_accounts.saturating_add(count);
                if listed_accounts > 4096 {
                    return Err(err(
                        at,
                        "basic_auth.users exceeds 4096 accounts across routes",
                    ));
                }
                ascii_paths_only = last > 0;
            }
            let route = spec
                .compile(base, &named, &mut pools, i == last)
                .map_err(|(pos, e)| err(pos.unwrap_or(at), &format!("site.route: {e}")))?;
            if session {
                route.check_identity_edits().map_err(|e| err(at, e))?;
            }
            if let Some(root) = route.root() {
                roots.push((at, root.to_owned()))
            }
            routes.push(route);
        }
        sites.insert(
            host,
            Site {
                tls,
                compress: site.compress,
                exceptions: site.http_exceptions,
                errors,
                routes,
                ascii_paths_only,
                session,
            },
        );
    }
    let state_dir = base
        .canonicalize()
        .map_err(|e| err(0, &e.to_string()))?
        .join(".kubio");
    let mut static_roots = Vec::new();
    for (pos, root) in roots {
        if file.canonicalize().is_ok_and(|p| p.starts_with(&root))
            || state_dir.starts_with(&root)
            || root.starts_with(&state_dir)
            || policies
                .iter()
                .filter_map(|(_, p)| p.key_path())
                .any(|key| {
                    base.join(key)
                        .canonicalize()
                        .is_ok_and(|p| p.starts_with(&root))
                })
        {
            return Err(err(
                pos,
                "files.root contains private configuration or keys, use a separate ./public",
            ));
        }
        static_roots.push(root);
    }
    let https = policies
        .iter()
        .any(|(_, p)| p.enabled())
        .then_some(s.https_listen);
    if s.http_listen.port() == 0
        || https.is_some_and(|p| p.port() == 0 || p == s.http_listen)
        || (s.http3 && https.is_none())
    {
        return Err(err(
            start,
            "server listeners must use distinct nonzero addresses, http3 requires a TLS site (try 127.0.0.1:8443)",
        ));
    }
    let site_names = policies.iter().map(|(host, _)| host.clone()).collect();
    let plan = tls::Plan::new(policies, s.acme, base, static_roots.into())
        .map_err(|e| err(start, &format!("TLS: {e}")))?;
    Ok(Config {
        http: s.http_listen,
        https,
        http3: s.http3,
        limits: s.limits,
        access_log: s.access_log,
        sites,
        pool_names,
        pools,
        site_names,
        certificate_alerts: s.certificate_alerts,
        plan: https.map(|_| plan),
    })
}
