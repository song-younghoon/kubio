//! SNI and certificate policy. Handshakes only read already prepared keys.
mod acme;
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
    fs,
    net::IpAddr,
    path::{Path, PathBuf},
    sync::{Arc, RwLock},
};
use time::OffsetDateTime;
use tokio::task::JoinHandle;

#[derive(Clone, Default, Deserialize, Eq, Hash, PartialEq)]
#[serde(default, deny_unknown_fields)]
pub struct Options {
    challenge: Challenge,
    directory: Option<String>,
    ca_cert: Option<PathBuf>,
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
    Manual(Leaf),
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
    ) -> Result<Self, String> {
        options.validate(base)?;
        let mut hosts = Vec::new();
        for (host, policy) in sites {
            if host.parse::<IpAddr>().is_ok()
                || ServerName::try_from(host.trim_start_matches("*.")).is_err()
            {
                return Err("site.host: TLS requires a DNS name and SNI, e.g. localhost".into());
            }
            let source = match policy {
                Policy::Mode(Mode::Off) => continue,
                Policy::Manual { cert, key } => {
                    let cert = fs::read(base.join(cert))
                        .map_err(|_| "site.tls.cert: provide readable chain.pem")?;
                    let key = fs::read(base.join(key))
                        .map_err(|_| "site.tls.key: provide readable key.pem")?;
                    let leaf = Leaf::parse(&host, &cert, &key).map_err(
                        |_| "site.tls: provide matching PEM certificate/key and DNS SAN",
                    )?;
                    if !leaf.valid() {
                        return Err("site.tls.cert: provide a currently valid certificate".into());
                    }
                    Source::Manual(leaf)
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
        let mut jobs = Vec::new();
        for (host, source) in self.hosts {
            let slot = match source {
                Source::Manual(leaf) => Slot::fixed(leaf),
                Source::Local => {
                    storage::private_dir(&self.storage)?;
                    let leaf = storage::local_cert(&self.storage, &host)?;
                    let base = self.storage.clone();
                    let name = host.clone();
                    Slot::managed(Some(leaf), |state| storage::renew_local(base, name, state))
                }
                Source::Acme => {
                    storage::private_dir(&self.storage)?;
                    acme::subscribe(&self.storage, &host, self.options.clone())?
                }
            };
            names.insert(host, slot.material.clone());
            if slot.job.is_some() {
                jobs.push(slot);
            }
        }
        let resolver = Arc::new(Resolver(names));
        let mut config = ServerConfig::builder_with_provider(Arc::new(server_provider()))
            .with_safe_default_protocol_versions()?
            .with_no_client_auth()
            .with_cert_resolver(resolver.clone());
        config.alpn_protocols = vec![b"h2".to_vec(), b"http/1.1".to_vec(), b"acme-tls/1".to_vec()];
        Ok(Arc::new(Service {
            config: Arc::new(config),
            jobs,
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

struct Leaf {
    key: Arc<CertifiedKey>,
    start: i64,
    end: i64,
}

impl Leaf {
    fn parse(host: &str, cert: &[u8], key: &[u8]) -> Result<Self, BoxError> {
        let chain = CertificateDer::pem_slice_iter(cert).collect::<Result<Vec<_>, _>>()?;
        let key = CertifiedKey::from_der(chain, PrivateKeyDer::from_pem_slice(key)?, &provider())?;
        key.keys_match()?;
        let cert = key.end_entity_cert()?;
        let (_, x509) = x509_parser::parse_x509_certificate(cert).map_err(|_| "bad X.509")?;
        if x509.is_ca()
            || x509
                .extended_key_usage()?
                .is_some_and(|eku| !eku.value.any && !eku.value.server_auth)
            || x509
                .key_usage()?
                .is_some_and(|usage| !usage.value.digital_signature())
        {
            return Err("certificate is not valid for server authentication".into());
        }
        let validity = x509.validity();
        let name = host.replacen("*.", "kubio-verify.", 1);
        verify_server_name(
            &ParsedCertificate::try_from(cert)?,
            &ServerName::try_from(name)?,
        )?;
        if host.starts_with("*.")
            && !x509.subject_alternative_name()?.is_some_and(|san| {
                san.value.general_names.iter().any(|name| matches!(name,
                x509_parser::extensions::GeneralName::DNSName(san) if san.eq_ignore_ascii_case(host)
            ))
            })
        {
            return Err("missing wildcard SAN".into());
        }
        Ok(Self {
            start: validity.not_before.timestamp(),
            end: validity.not_after.timestamp(),
            key: Arc::new(key),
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

#[derive(Default)]
struct Material {
    leaf: Option<Leaf>,
    proof: Option<Proof>,
}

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
        let material = Arc::new(RwLock::new(Material { leaf, proof: None }));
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

    fn fixed(leaf: Leaf) -> Arc<Self> {
        Arc::new(Self {
            material: Arc::new(RwLock::new(Material {
                leaf: Some(leaf),
                proof: None,
            })),
            job: None,
            ready: Arc::default(),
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

struct Resolver(HashMap<String, Arc<RwLock<Material>>>);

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
        let slot = self.0.get(&host).or_else(|| {
            let (_, suffix) = host.split_once('.')?;
            self.0.get(&format!("*.{suffix}"))
        })?;
        let state = slot.read().ok()?;
        if hello
            .alpn()
            .is_some_and(|mut protocols| protocols.any(|p| p == b"acme-tls/1"))
        {
            if hello.alpn()?.count() == 1
                && let Some(Proof::Alpn(cert)) = &state.proof
            {
                return Some(cert.clone());
            }
            return None;
        }
        state
            .leaf
            .as_ref()
            .filter(|leaf| leaf.valid())
            .map(|leaf| leaf.key.clone())
    }
}

pub struct Service {
    config: Arc<ServerConfig>,
    resolver: Arc<Resolver>,
    jobs: Vec<Arc<Slot>>,
}

impl Service {
    /// Called only after listener preparation has succeeded for the entire candidate.
    pub fn start(&self) {
        for slot in &self.jobs {
            slot.ready.notify_one();
        }
    }

    pub fn config(&self) -> Arc<ServerConfig> {
        self.config.clone()
    }

    pub fn challenge(&self, host: &str, path: &str) -> Option<String> {
        let token = path.strip_prefix("/.well-known/acme-challenge/")?;
        let state = self.resolver.0.get(host)?.read().ok()?;
        match &state.proof {
            Some(Proof::Http {
                token: expected,
                value,
            }) if token == expected => Some(value.clone()),
            _ => None,
        }
    }

    pub fn expires(&self) -> u64 {
        self.resolver
            .0
            .values()
            .map(|slot| {
                slot.read()
                    .unwrap()
                    .leaf
                    .as_ref()
                    .map_or(0, |l| l.end.max(0) as u64)
            })
            .min()
            .unwrap_or(0)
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
