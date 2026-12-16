//! Orders are shared across reloads. One pending challenge per host, never on-demand.
use super::{Challenge, Leaf, Material, Options, Proof, Slot, now, storage};
use crate::BoxError;
use base64::{Engine, engine::general_purpose::STANDARD};
use instant_acme::{
    Account, AuthorizationStatus, ChallengeType, Identifier, LetsEncrypt, NewAccount, NewOrder,
    OrderStatus, RetryPolicy,
};
use rcgen::{CertificateParams, CustomExtension, KeyPair};
use std::{
    collections::HashMap,
    path::{Path, PathBuf},
    sync::{Arc, LazyLock, Mutex, RwLock, Weak},
    time::Duration,
};
use tokio::{
    task::spawn_blocking,
    time::{sleep, timeout},
};

impl Options {
    pub(super) fn validate(&mut self, base: &Path) -> Result<(), String> {
        match (&self.directory, &mut self.ca_cert) {
            (None, None) => Ok(()),
            (Some(url), Some(root)) => {
                let uri = url
                    .parse::<http::Uri>()
                    .map_err(|_| "server.acme.directory: invalid HTTPS URL")?;
                if uri.scheme_str() != Some("https")
                    || uri.host() != Some("127.0.0.1")
                    || uri.port_u16().unwrap_or(0) == 0
                    || uri.path_and_query().is_none_or(|p| p.as_str() != "/dir")
                    || url.contains('@')
                {
                    return Err(
                        "server.acme.directory: use https://127.0.0.1:14000/dir for Pebble".into(),
                    );
                }
                *root = base.join(&root);
                use rustls::pki_types::{CertificateDer, pem::PemObject};
                let anchor = std::fs::read(&*root)
                    .map_err(|_| "server.acme.ca_cert: provide a readable PEM trust anchor")?;
                let der = CertificateDer::from_pem_slice(&anchor)
                    .map_err(|_| "server.acme.ca_cert: invalid PEM")?;
                // Retain only the validated public anchor, even for a mixed PEM input.
                let anchor = format!(
                    "-----BEGIN CERTIFICATE-----\n{}\n-----END CERTIFICATE-----\n",
                    STANDARD.encode(&der)
                )
                .into_bytes();
                rustls::RootCertStore::empty()
                    .add(der)
                    .map_err(|_| "server.acme.ca_cert: invalid root")?;
                self.anchor = Some(Arc::new(anchor));
                Ok(())
            }
            _ => Err("server.acme: provide both directory and ca_cert for Pebble".into()),
        }
    }

    async fn account(&self, dir: &Path) -> Result<Account, BoxError> {
        static SERIAL: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
        let _guard = SERIAL.lock().await;
        let url = self
            .directory
            .as_deref()
            .unwrap_or(LetsEncrypt::Production.url());
        let path = dir.join("account.json");
        let ca = self.anchor.clone();
        let pinned = dir.join("api-root.pem");
        let builder = spawn_blocking(move || -> Result<_, BoxError> {
            if let Some(expected) = ca {
                storage::private_file(&pinned)?;
                if std::fs::read(&pinned)? != *expected {
                    return Err("changed API anchor".into());
                }
                Ok(Account::builder_with_root(pinned)?)
            } else {
                Ok(Account::builder()?)
            }
        })
        .await??;
        let file_lock = storage::lock(&dir.join("account.lock"))?;
        if path.try_exists()? {
            storage::private_file(&path)?;
            let data: serde_json::Value = serde_json::from_slice(&tokio::fs::read(path).await?)?;
            if data["directory"] != url {
                return Err("account directory mismatch".into());
            }
            return Ok(builder
                .from_credentials(serde_json::from_value(data)?)
                .await?);
        }
        let (account, credentials) = builder
            .create(
                &NewAccount {
                    contact: &[],
                    terms_of_service_agreed: true,
                    only_return_existing: false,
                },
                url.to_owned(),
                None,
            )
            .await?;
        let data = serde_json::to_vec(&credentials)?;
        spawn_blocking(move || {
            // The write outlives its waiter when the order is cancelled.
            let _lock = file_lock;
            storage::save(&path, &data)
        })
        .await??;
        Ok(account)
    }
}

#[derive(Hash, PartialEq, Eq)]
struct Job {
    account_dir: PathBuf,
    pem: PathBuf,
    host: String,
    options: Options,
}

type Jobs = HashMap<Arc<Job>, Weak<Slot>>;

// A loopback port may be reused by an unrelated authority. Persist the
// approved API trust input, so a later reload cannot repoint an existing job.
fn authority_dir(base: &Path, options: &Options) -> Result<PathBuf, BoxError> {
    let Some(url) = &options.directory else {
        let dir = base.join("letsencrypt");
        storage::private_dir(&dir)?;
        return Ok(dir);
    };
    let pem = options.anchor.as_ref().ok_or("missing trust anchor")?;
    let port = url.parse::<http::Uri>()?.port_u16().ok_or("no port")?;
    let mut dir = base.join(format!("pebble-{port}"));
    storage::private_dir(&dir)?;
    let anchor = dir.join("api-root.pem");
    if anchor.try_exists()? {
        storage::private_file(&anchor)?;
        if std::fs::read(&anchor)? == **pem {
            return Ok(dir);
        }
    } else if dir.read_dir()?.next().is_none() {
        storage::save(&anchor, pem)?;
        return Ok(dir);
    }
    // Includes pre-M32 Pebble directories for which the original trust anchor
    // cannot be established. Preserve them without importing their account.
    dir = base.join(format!("pebble-{port}-{}", super::fingerprint(pem)));
    storage::private_dir(&dir)?;
    let anchor = dir.join("api-root.pem");
    if !anchor.try_exists()? {
        storage::save(&anchor, pem)?
    }
    storage::private_file(&anchor)?;
    if std::fs::read(&anchor)? != **pem {
        return Err("API anchor mismatch".into());
    }
    Ok(dir)
}

pub(super) fn subscribe(base: &Path, host: &str, options: Options) -> Result<Arc<Slot>, BoxError> {
    static REGISTRY: LazyLock<Mutex<Jobs>> = LazyLock::new(Mutex::default);
    let dir = authority_dir(base, &options)?;
    let names = dir.join("names");
    storage::private_dir(&names)?;
    let domain = names.join(host);
    storage::private_dir(&domain)?;
    let job = Arc::new(Job {
        account_dir: dir,
        pem: domain.join("bundle.pem"),
        host: host.into(),
        options,
    });
    let mut registry = REGISTRY.lock().unwrap();
    registry.retain(|_, slot| slot.strong_count() != 0);
    if let Some(slot) = registry.get(&job).and_then(Weak::upgrade) {
        return Ok(slot);
    }
    let leaf = storage::load(&job.pem, host)?;
    if let Some(existing) = &leaf {
        job.verify_issuer(existing)?;
    }
    let slot = Slot::managed(leaf, |state| job.clone().maintain(state));
    registry.insert(job, Arc::downgrade(&slot));
    Ok(slot)
}

impl Job {
    async fn maintain(self: Arc<Self>, state: Arc<RwLock<Material>>) {
        static ORDERS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(4);
        let mut backoff = 5;
        loop {
            let renewal = state.read().unwrap().leaf.as_ref().map_or(0, Leaf::renewal);
            if renewal > now() {
                sleep(Duration::from_secs((renewal - now()).clamp(1, 3600) as u64)).await;
                continue;
            }
            let permit = ORDERS.acquire().await.unwrap();
            let renewing = {
                let mut m = state.write().unwrap();
                m.begin();
                m.leaf.is_some()
            };
            let mut phase = "storage";
            let result = timeout(Duration::from_secs(120), self.order(&state, &mut phase)).await;
            drop(permit);
            {
                let mut m = state.write().unwrap();
                m.proof = None;
                let timed_out = result.is_err();
                if let Ok(Ok(leaf)) = result {
                    // Recheck after persistence and scheduler delays.
                    if leaf.valid() {
                        m.publish(leaf);
                        super::inventory::acme_result(renewing, true);
                        backoff = 5;
                        continue;
                    }
                    phase = "candidate";
                }
                let reason = if timed_out {
                    "timeout"
                } else {
                    match phase {
                        "storage" => "state_io",
                        "candidate" => "invalid_certificate",
                        "authorization" => "validation_failed",
                        "account" => "account_unavailable",
                        "order" => "order_failed",
                        _ => "finalization_failed",
                    }
                };
                m.failure(phase, reason, Some(backoff));
                super::inventory::acme_result(renewing, false);
            }
            eprintln!(
                r#"{{"event":"acme_error","host":"{}","phase":"{phase}","retry_seconds":{backoff}}}"#,
                self.host
            );
            sleep(Duration::from_secs(backoff as u64)).await;
            backoff = (backoff * 2).min(3600);
        }
    }

    fn verify_issuer(&self, leaf: &Leaf) -> Result<(), BoxError> {
        if self.options.directory.is_none() {
            let roots =
                rustls::RootCertStore::from_iter(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
            leaf.verify_chain(&roots)?;
        }
        Ok(())
    }

    async fn order(
        &self,
        state: &RwLock<Material>,
        phase: &mut &'static str,
    ) -> Result<Leaf, BoxError> {
        let path = self.pem.clone();
        let host = self.host.clone();
        let (_guard, existing) = spawn_blocking(move || {
            let guard = storage::lock(&path.with_extension("lock"))?;
            Ok::<_, BoxError>((guard, storage::load(&path, &host)?))
        })
        .await??;
        if let Some(existing) = existing
            && existing.renewal() > now()
        {
            *phase = "candidate";
            self.verify_issuer(&existing)?;
            return Ok(existing);
        }
        *phase = "account";
        let account = self.options.account(&self.account_dir).await?;
        *phase = "order";
        let ids = [Identifier::Dns(self.host.clone())];
        let mut order = account.new_order(&NewOrder::new(&ids)).await?;
        *phase = "authorization";
        let mut authorizations = order.authorizations();
        while let Some(auth) = authorizations.next().await {
            let mut auth = auth?;
            if auth.identifier().to_string() != self.host {
                return Err("unexpected ACME identifier".into());
            }
            match auth.status {
                AuthorizationStatus::Valid => continue,
                AuthorizationStatus::Pending => {}
                _ => return Err("invalid authorization".into()),
            }
            let kind = match self.options.challenge {
                Challenge::Http => ChallengeType::Http01,
                Challenge::Alpn => ChallengeType::TlsAlpn01,
            };
            let mut challenge = auth.challenge(kind).ok_or("challenge unavailable")?;
            let value = challenge.key_authorization();
            let proof = match self.options.challenge {
                Challenge::Http => Proof::Http {
                    token: challenge.token.clone(),
                    value: value.as_str().into(),
                },
                Challenge::Alpn => {
                    let mut params = CertificateParams::new(vec![self.host.clone()])?;
                    params
                        .custom_extensions
                        .push(CustomExtension::new_acme_identifier(
                            value.digest().as_ref(),
                        ));
                    let key = KeyPair::generate()?;
                    let cert = params.self_signed(&key)?;
                    // RFC 8737 makes acmeIdentifier critical. WebPKI intentionally
                    // rejects this proof as a normal end-entity certificate.
                    let der = rustls::pki_types::PrivatePkcs8KeyDer::from(key.serialize_der());
                    let signer = super::provider()
                        .key_provider
                        .load_private_key(der.into())?;
                    Proof::Alpn(Arc::new(rustls::sign::CertifiedKey::new(
                        vec![cert.der().clone()],
                        signer,
                    )))
                }
            };
            state.write().unwrap().proof = Some(proof);
            challenge.set_ready().await?;
        }
        if order.poll_ready(&RetryPolicy::default()).await? != OrderStatus::Ready {
            return Err("order not ready".into());
        }
        state.write().unwrap().proof = None;
        *phase = "finalization";
        let key = order.finalize().await?;
        let chain = order.poll_certificate(&RetryPolicy::default()).await?;
        *phase = "candidate";
        let leaf = self.candidate(&chain, &key)?;
        *phase = "storage";
        let path = self.pem.clone();
        let validity = leaf.start..leaf.end;
        spawn_blocking(move || {
            // A timed-out writer still owns the host lock until it stops.
            let _lock = _guard;
            storage::save_if(&path, format!("{chain}\n{key}").as_bytes(), || {
                validity.contains(&now())
            })
        })
        .await??;
        Ok(leaf)
    }

    fn candidate(&self, chain: &str, key: &str) -> Result<Leaf, BoxError> {
        let leaf = Leaf::parse(&self.host, chain.as_bytes(), key.as_bytes())?;
        // Public orders must chain to a trusted CA before replacing a working key.
        // Pebble's ephemeral issuance root is independent of its API trust anchor.
        self.verify_issuer(&leaf)?;
        if !leaf.valid() || leaf.renewal() <= now() {
            return Err("certificate validity too short".into());
        }
        Ok(leaf)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn test_job() -> Job {
        Job {
            account_dir: PathBuf::new(),
            pem: PathBuf::new(),
            host: "issued.test".into(),
            options: Options {
                directory: Some("https://127.0.0.1:14000/dir".into()),
                ..Options::default()
            },
        }
    }

    #[test]
    fn reject_invalid_issuance_before_persistence() {
        let job = test_job();
        let key = KeyPair::generate().unwrap();
        let mut params = CertificateParams::new(vec![job.host.clone()]).unwrap();
        let current = time::OffsetDateTime::now_utc();
        let pem = |p: &CertificateParams| p.self_signed(&key).unwrap().pem();
        let secret = key.serialize_pem();
        assert!(job.candidate(&pem(&params), &secret).is_ok());
        assert!(
            job.candidate(&pem(&params), &KeyPair::generate().unwrap().serialize_pem())
                .is_err()
        );
        assert!(
            job.candidate(
                &pem(&CertificateParams::new(vec!["elsewhere.test".into()]).unwrap()),
                &secret
            )
            .is_err()
        );
        params.not_before = current - time::Duration::days(10);
        params.not_after = current + time::Duration::hours(1);
        assert!(job.candidate(&pem(&params), &secret).is_err());
        params.not_after = current - time::Duration::hours(1);
        assert!(job.candidate(&pem(&params), &secret).is_err());
        params.not_before = current + time::Duration::days(3);
        params.not_after = current + time::Duration::days(4);
        assert!(job.candidate(&pem(&params), &secret).is_err());
        let public = Job {
            options: Options::default(),
            ..job
        };
        assert!(
            public
                .candidate(
                    &pem(&CertificateParams::new(vec![public.host.clone()]).unwrap()),
                    &secret
                )
                .is_err()
        );
    }

    #[test]
    fn anchor_change_at_same_path_never_reuses_account_or_order() {
        let base = std::env::temp_dir().join(format!(
            "kubio-trust-{}-{}",
            std::process::id(),
            fastrand::u64(..)
        ));
        storage::private_dir(&base).unwrap();
        let root = base.join("ca.pem");
        let mut opt = test_job().options;
        opt.ca_cert = Some(root.clone());
        for _ in 0..2 {
            let key = KeyPair::generate().unwrap();
            let pem = CertificateParams::new(vec!["localhost".to_string()])
                .unwrap()
                .self_signed(&key)
                .unwrap()
                .pem();
            std::fs::write(&root, format!("{pem}{}", key.serialize_pem())).unwrap();
            let mut updated = opt.clone();
            updated.validate(&base).unwrap();
            let dir = authority_dir(&base, &updated).unwrap();
            let bytes = std::fs::read_to_string(dir.join("api-root.pem")).unwrap();
            assert!(!bytes.contains("PRIVATE KEY"));
            assert_eq!(dir, authority_dir(&base, &updated).unwrap());
            if opt.anchor.is_some() {
                assert!(updated != opt);
                assert_ne!(dir, authority_dir(&base, &opt).unwrap());
            }
            opt = updated;
        }
        std::fs::remove_dir_all(base).unwrap();
    }
}
