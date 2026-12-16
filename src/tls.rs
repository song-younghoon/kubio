//! SNI and certificate policy. Handshakes only read already prepared keys.
mod acme;
pub(crate) mod history;
mod inventory;
mod monitor;
pub(crate) mod risk;
use inventory::{Files, Progress};
pub use inventory::{assignments, earliest, inventory, metrics};
pub use monitor::Monitor;
pub(crate) use monitor::{write_finished, write_started};
pub use risk::Policy as AlertPolicy;
mod storage;

use crate::BoxError;
use rustls::{
    ServerConfig,
    client::verify_server_name,
    pki_types::{CertificateDer, PrivateKeyDer, ServerName, pem::PemObject},
    server::{ClientHello, ParsedCertificate, ResolvesServerCert},
    sign::CertifiedKey,
};
use serde::Deserialize;
use std::{
    collections::HashMap,
    net::IpAddr,
    path::{Path, PathBuf},
    sync::{Arc, Mutex, RwLock},
};
use time::OffsetDateTime;
use tokio::task::JoinHandle;

#[derive(Clone, Default, Deserialize, Eq, Hash, PartialEq)]
#[serde(default, deny_unknown_fields)]
pub struct Options {
    challenge: Challenge,
    directory: Option<String>,
    ca_cert: Option<PathBuf>,
    #[serde(skip)]
    anchor: Option<Arc<Vec<u8>>>,
}

#[derive(Clone, Copy, Default, Deserialize, Eq, Hash, PartialEq)]
enum Challenge {
    #[default]
    #[serde(rename = "http-01")]
    Http,
    #[serde(rename = "tls-alpn-01")]
    Alpn,
}

#[derive(Clone, Default, Deserialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum Policy {
    Mode(Mode),
    Manual {
        cert: PathBuf,
        key: PathBuf,
    },
    #[default]
    #[serde(skip)]
    Default,
}

#[derive(Clone, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Mode {
    Auto,
    Local,
    Off,
}

impl Policy {
    pub fn enabled(&self) -> bool {
        !matches!(self, Self::Mode(Mode::Off))
    }

    pub fn key_path(&self) -> Option<&Path> {
        match self {
            Self::Manual { key, .. } => Some(key),
            _ => None,
        }
    }
}

pub struct Plan {
    hosts: Vec<(String, Source)>,
    options: Options,
    storage: PathBuf,
}

enum Source {
    Local,
    Acme,
    Manual(Files, Leaf),
    Off,
}

fn local(host: &str) -> bool {
    !host.contains('.')
        || [
            "localhost",
            "local",
            "localdomain",
            "test",
            "internal",
            "invalid",
            "example",
            "example.com",
            "example.net",
            "example.org",
            "arpa",
            "onion",
        ]
        .iter()
        .any(|suffix| {
            host == *suffix || host.strip_suffix(suffix).is_some_and(|s| s.ends_with('.'))
        })
}

impl Plan {
    pub fn new(
        sites: Vec<(String, Policy)>,
        mut options: Options,
        base: &Path,
        static_roots: Arc<[PathBuf]>,
    ) -> Result<Self, String> {
        options.validate(base)?;
        let mut hosts = Vec::new();
        for (site, (host, policy)) in sites.into_iter().enumerate() {
            if !policy.enabled() {
                hosts.push((host, Source::Off));
                continue;
            }
            if host.parse::<IpAddr>().is_ok()
                || ServerName::try_from(host.trim_start_matches("*.")).is_err()
            {
                return Err("site.host: TLS requires a DNS name and SNI, e.g. localhost".into());
            }
            let source = match policy {
                Policy::Mode(Mode::Off) => continue,
                Policy::Manual { cert, key } => {
                    let files = Files::new(
                        site,
                        host.clone(),
                        base.join(cert),
                        base.join(key),
                        static_roots.clone(),
                    );
                    let leaf = files.read().map_err(|code| {
                        format!("site[{site}].tls: {code}. Provide matching PEM certificate/key, DNS SAN and valid dates")
                    })?;
                    Source::Manual(files, leaf)
                }
                Policy::Mode(Mode::Local) => Source::Local,
                _ if local(&host) && !(options.directory.is_some() && host.ends_with(".test")) => {
                    Source::Local
                }
                _ if host.starts_with("*.") => {
                    return Err(
                        "site.tls: wildcard ACME needs DNS-01 (unsupported), use manual cert/key"
                            .into(),
                    );
                }
                _ => Source::Acme,
            };
            hosts.push((host, source));
        }
        Ok(Self {
            hosts,
            options,
            storage: base.join(".kubio/tls"),
        })
    }

    pub async fn activate(self) -> Result<Arc<Service>, String> {
        tokio::task::spawn_blocking(move || self.build())
            .await
            .map_err(|_| "server.acme: preparation task failed")?
            .map_err(|_| {
                "site.tls: verify .kubio/tls ownership, permissions and stored PEM files".into()
            })
    }

    fn build(self) -> Result<Arc<Service>, BoxError> {
        let mut names = HashMap::new();
        let mut manual = Vec::new();
        let mut bundle = Vec::new();
        let mut jobs = Vec::new();
        for (host, source) in self.hosts {
            let entry = match source {
                Source::Off => Entry::Off,
                Source::Manual(files, leaf) => {
                    let idx = manual.len();
                    manual.push(files);
                    bundle.push(Material::new(Some(leaf)));
                    Entry::Manual(idx)
                }
                Source::Acme | Source::Local => {
                    storage::private_dir(&self.storage)?;
                    let (kind, slot) = if matches!(source, Source::Local) {
                        ("local", storage::subscribe(&self.storage, &host)?)
                    } else {
                        (
                            "acme",
                            acme::subscribe(&self.storage, &host, self.options.clone())?,
                        )
                    };
                    let entry = Entry::Managed(kind, slot.material.clone());
                    jobs.push(slot);
                    entry
                }
            };
            names.insert(host, entry);
        }
        let resolver = Arc::new(Resolver {
            names,
            bundle: arc_swap::ArcSwap::from_pointee(bundle),
        });
        let mut config = ServerConfig::builder_with_provider(Arc::new(server_provider()))
            .with_safe_default_protocol_versions()?
            .with_no_client_auth()
            .with_cert_resolver(resolver.clone());
        config.alpn_protocols = vec![b"h2".to_vec(), b"http/1.1".to_vec(), b"acme-tls/1".to_vec()];
        Ok(Arc::new(Service {
            config: Arc::new(config),
            jobs: Mutex::new(jobs),
            manual,
            resolver,
        }))
    }
}

// With two rustls providers enabled, implicit selection in instant-acme is
// ambiguous. Keep the existing client policy for its HTTPS connections.
pub fn install_client_provider() -> Result<(), String> {
    provider()
        .install_default()
        .map_err(|_| "rustls provider already installed".into())
}

fn server_provider() -> rustls::crypto::CryptoProvider {
    // Add the hybrid group for inbound TLS and QUIC. Keep all existing
    // classical groups and let rustls select the strongest mutual group.
    let mut server = provider();
    server
        .kx_groups
        .insert(0, rustls::crypto::aws_lc_rs::kx_group::X25519MLKEM768);
    server
}

#[allow(
    deprecated,
    reason = "rustls 0.23.49 flags ring for lack of post-quantum support"
)]
fn provider() -> rustls::crypto::CryptoProvider {
    rustls::crypto::ring::default_provider()
}

fn fingerprint(der: &[u8]) -> String {
    use rustls::crypto::aws_lc_rs::cipher_suite::TLS13_AES_128_GCM_SHA256;
    use std::fmt::Write;
    let digest = TLS13_AES_128_GCM_SHA256
        .tls13()
        .unwrap()
        .common
        .hash_provider
        .hash(der);
    let mut out = String::with_capacity(64);
    for byte in digest.as_ref() {
        write!(out, "{byte:02x}").unwrap();
    }
    out
}

#[derive(Clone)]
struct Leaf {
    fingerprint: String,
    key: Arc<CertifiedKey>,
    start: i64,
    end: i64,
}

impl Leaf {
    fn parse(host: &str, cert: &[u8], key: &[u8]) -> Result<Self, &'static str> {
        let chain = CertificateDer::pem_slice_iter(cert)
            .collect::<Result<Vec<_>, _>>()
            .map_err(|_| "invalid_chain")?;
        let first = chain.first().ok_or("invalid_chain")?;
        let (tail, x509) =
            x509_parser::parse_x509_certificate(first).map_err(|_| "invalid_chain")?;
        if !tail.is_empty() {
            return Err("invalid_chain");
        }
        // Structural validation only. Public trust requires an explicit root set.
        let mut issuer = x509.issuer().as_raw().to_vec();
        for der in &chain[1..] {
            let (tail, ca) =
                x509_parser::parse_x509_certificate(der).map_err(|_| "invalid_chain")?;
            if !tail.is_empty() || !ca.is_ca() || ca.subject().as_raw() != issuer {
                return Err("invalid_chain");
            }
            issuer = ca.issuer().as_raw().to_vec();
        }
        if x509.is_ca()
            || x509
                .extended_key_usage()
                .map_err(|_| "invalid_usage")?
                .is_some_and(|eku| !eku.value.any && !eku.value.server_auth)
            || x509
                .key_usage()
                .map_err(|_| "invalid_usage")?
                .is_some_and(|usage| !usage.value.digital_signature())
        {
            return Err("invalid_usage");
        }
        let name = host.replacen("*.", "kubio-verify.", 1);
        verify_server_name(
            &ParsedCertificate::try_from(first).map_err(|_| "invalid_chain")?,
            &ServerName::try_from(name).map_err(|_| "invalid_san")?,
        )
        .map_err(|_| "invalid_san")?;
        if host.starts_with("*.") {
            let san = x509
                .subject_alternative_name()
                .map_err(|_| "invalid_san")?
                .ok_or("invalid_san")?;
            if !san.value.general_names.iter().any(|name| {
                matches!(name, x509_parser::extensions::GeneralName::DNSName(dns) if dns.eq_ignore_ascii_case(host))
            }) {
                return Err("invalid_san");
            }
        }
        let start = x509.validity().not_before.timestamp();
        let end = x509.validity().not_after.timestamp();
        let fingerprint = fingerprint(first);
        let key = PrivateKeyDer::from_pem_slice(key).map_err(|_| "invalid_key")?;
        let key = CertifiedKey::from_der(chain, key, &provider()).map_err(|_| "key_mismatch")?;
        key.keys_match().map_err(|_| "key_mismatch")?;
        Ok(Self {
            key: Arc::new(key),
            start,
            end,
            fingerprint,
        })
    }

    fn verify_chain(&self, roots: &rustls::RootCertStore) -> Result<(), BoxError> {
        rustls::client::verify_server_cert_signed_by_trust_anchor(
            &ParsedCertificate::try_from(self.key.end_entity_cert()?)?,
            roots,
            &self.key.cert[1..],
            rustls::pki_types::UnixTime::now(),
            provider().signature_verification_algorithms.all,
        )?;
        Ok(())
    }

    fn valid(&self) -> bool {
        (self.start..self.end).contains(&now())
    }

    fn renewal(&self) -> i64 {
        self.end - ((self.end - self.start) / 3).clamp(1, 30 * 86400)
    }
}

fn now() -> i64 {
    OffsetDateTime::now_utc().unix_timestamp()
}

#[derive(Clone)]
struct Material {
    subscription: Option<monitor::Subscription>,
    born: std::time::Instant,
    progress: Progress,
    leaf: Option<Leaf>,
    proof: Option<Proof>,
}

#[derive(Clone)]
enum Proof {
    Http { token: String, value: String },
    Alpn(Arc<CertifiedKey>),
}

struct Slot {
    material: Arc<RwLock<Material>>,
    job: Option<JoinHandle<()>>,
    ready: Arc<tokio::sync::Notify>,
}

impl Slot {
    fn managed<F: Future<Output = ()> + Send + 'static>(
        leaf: Option<Leaf>,
        worker: impl FnOnce(Arc<RwLock<Material>>) -> F,
    ) -> Arc<Self> {
        let material = Arc::new(RwLock::new(Material::new(leaf)));
        let ready = Arc::new(tokio::sync::Notify::new());
        let signal = ready.clone();
        let task = worker(material.clone());
        let job = tokio::spawn(async move {
            signal.notified().await;
            task.await;
        });
        Arc::new(Self {
            material,
            job: Some(job),
            ready,
        })
    }
}

impl Drop for Slot {
    fn drop(&mut self) {
        if let Some(job) = &self.job {
            job.abort();
        }
    }
}

enum Entry {
    Off,
    Manual(usize),
    Managed(&'static str, Arc<RwLock<Material>>),
}

struct Resolver {
    names: HashMap<String, Entry>,
    bundle: arc_swap::ArcSwap<Vec<Material>>,
}

impl std::fmt::Debug for Resolver {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("SNI resolver")
    }
}

impl ResolvesServerCert for Resolver {
    fn resolve(&self, hello: ClientHello<'_>) -> Option<Arc<CertifiedKey>> {
        let host = hello
            .server_name()?
            .trim_end_matches('.')
            .to_ascii_lowercase();
        let entry = self.names.get(&host).or_else(|| {
            let (_, suffix) = host.split_once('.')?;
            self.names.get(&format!("*.{suffix}"))
        })?;
        let challenge = hello
            .alpn()
            .is_some_and(|mut p| p.any(|s| s == b"acme-tls/1"));
        let resolve = |state: &Material| {
            if challenge {
                if hello.alpn()?.count() == 1
                    && let Some(Proof::Alpn(key)) = &state.proof
                {
                    return Some(key.clone());
                }
                return None;
            }
            state
                .leaf
                .as_ref()
                .filter(|l| l.valid())
                .map(|l| l.key.clone())
        };
        match entry {
            Entry::Off => None,
            Entry::Manual(i) => resolve(&self.bundle.load()[*i]),
            Entry::Managed(_, state) => resolve(&*state.read().ok()?),
        }
    }
}

pub struct Service {
    config: Arc<ServerConfig>,
    resolver: Arc<Resolver>,
    manual: Vec<Files>,
    jobs: Mutex<Vec<Arc<Slot>>>,
}

impl Service {
    pub fn start(&self) {
        for slot in self.jobs.lock().unwrap().iter() {
            slot.ready.notify_one();
        }
    }

    // Streaming requests may retain retired generations for a long time.
    // Release their workers now. The next generation owns any shared slots.
    pub fn retire(&self) {
        self.jobs.lock().unwrap().clear();
    }

    pub fn config(&self) -> Arc<ServerConfig> {
        self.config.clone()
    }

    pub fn challenge(&self, host: &str, path: &str) -> Option<String> {
        let token = path.strip_prefix("/.well-known/acme-challenge/")?;
        let Entry::Managed(_, state) = self.resolver.names.get(host)? else {
            return None;
        };
        let state = state.read().ok()?;
        match &state.proof {
            Some(Proof::Http {
                token: expected,
                value,
            }) if token == expected => Some(value.clone()),
            _ => None,
        }
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn inbound_kx_preserves_classical_fallbacks() {
        use rustls::NamedGroup;
        let server = super::server_provider();
        let mut groups = server.kx_groups.iter().map(|group| group.name());
        assert_eq!(groups.next(), Some(NamedGroup::X25519MLKEM768));
        assert!(groups.eq(super::provider().kx_groups.iter().map(|g| g.name())));
    }

    #[test]
    fn reserved_names() {
        for name in [
            "localhost",
            "private",
            "app.example.com",
            "x.invalid",
            "abc.test",
        ] {
            assert!(super::local(name));
        }
        assert!(!super::local("notexample.org"));
    }
}
