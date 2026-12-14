//! Orders are shared across reloads. One pending challenge per host, never on-demand.
use super::{Challenge, Leaf, Material, Options, Proof, Slot, now, storage};
use crate::BoxError;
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
                Account::builder_with_root(root)
                    .map_err(|_| "server.acme.ca_cert: provide a readable PEM trust anchor")?;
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
        let ca = self.ca_cert.clone();
        let builder = spawn_blocking(move || match ca {
            Some(ca) => Account::builder_with_root(ca),
            None => Account::builder(),
        })
        .await??;
        let _file = storage::lock(&dir.join("account.lock"))?;
        if path.try_exists()? {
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
        spawn_blocking(move || storage::save(&path, &data)).await??;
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

pub(super) fn subscribe(base: &Path, host: &str, options: Options) -> Result<Arc<Slot>, BoxError> {
    static REGISTRY: LazyLock<Mutex<Jobs>> = LazyLock::new(Mutex::default);
    let dir = match &options.directory {
        None => base.join("letsencrypt"),
        Some(url) => base.join(format!(
            "pebble-{}",
            url.parse::<http::Uri>()?.port_u16().unwrap()
        )),
    };
    storage::private_dir(&dir)?;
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
            let mut phase = "storage";
            let result = timeout(Duration::from_secs(120), self.order(&state, &mut phase)).await;
            state.write().unwrap().proof = None;
            drop(permit);
            match result {
                Ok(Ok(leaf)) => {
                    state.write().unwrap().leaf = Some(leaf);
                    backoff = 5;
                }
                _ => {
                    eprintln!(
                        r#"{{"event":"acme_error","host":"{}","phase":"{phase}","retry_seconds":{backoff}}}"#,
                        self.host
                    );
                    sleep(Duration::from_secs(backoff)).await;
                    backoff = (backoff * 2).min(3600);
                }
            }
        }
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
        let leaf = Leaf::parse(&self.host, chain.as_bytes(), key.as_bytes())?;
        // Public orders must chain to a trusted CA before replacing a working key.
        // Pebble's ephemeral issuance root is independent of its API trust anchor.
        if self.options.directory.is_none() {
            let roots =
                rustls::RootCertStore::from_iter(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
            leaf.verify_chain(&roots)?;
        }
        if !leaf.valid() || leaf.renewal() <= now() {
            return Err("certificate validity too short".into());
        }
        *phase = "storage";
        let path = self.pem.clone();
        spawn_blocking(move || storage::save(&path, format!("{chain}\n{key}").as_bytes()))
            .await??;
        Ok(leaf)
    }
}
