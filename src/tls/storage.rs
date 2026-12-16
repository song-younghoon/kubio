//! All key material stays in owner-only state files, outside the document roots.
use super::{Leaf, Material, Slot, now};
use crate::BoxError;
use rcgen::{
    BasicConstraints, CertificateParams, DnType, ExtendedKeyUsagePurpose, IsCa, Issuer, KeyPair,
    KeyUsagePurpose,
};
use rustls::pki_types::{CertificateDer, pem::PemObject};
use std::{
    collections::HashMap,
    fs::{self, DirBuilder, File, OpenOptions},
    io::Write,
    os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    sync::atomic::{AtomicUsize, Ordering},
    sync::{Arc, LazyLock, Mutex, RwLock, Weak},
};
use time::{Duration, OffsetDateTime};

pub(super) fn private_dir(path: &Path) -> Result<(), BoxError> {
    DirBuilder::new().recursive(true).mode(0o700).create(path)?;
    let meta = path.symlink_metadata()?;
    if !meta.is_dir()
        || meta.uid() != rustix::process::getuid().as_raw()
        || meta.mode() & 0o077 != 0
    {
        return Err("TLS state directory must have mode 0700".into());
    }
    Ok(())
}

pub(super) fn private_file(path: &Path) -> Result<(), BoxError> {
    let meta = path.symlink_metadata()?;
    if !meta.is_file()
        || meta.uid() != rustix::process::getuid().as_raw()
        || meta.mode() & 0o077 != 0
    {
        return Err("invalid private state".into());
    }
    Ok(())
}

pub(super) fn lock(path: &Path) -> Result<File, BoxError> {
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .open(path)?;
    private_file(path)?;
    file.try_lock()?;
    Ok(file)
}

pub(super) fn save(path: &Path, bytes: &[u8]) -> Result<(), BoxError> {
    save_if(path, bytes, || true)
}

pub(super) fn save_if(
    path: &Path,
    bytes: &[u8],
    acceptable: impl FnOnce() -> bool,
) -> Result<(), BoxError> {
    static COUNTER: AtomicUsize = AtomicUsize::new(0);
    private_dir(path.parent().ok_or("missing directory")?)?;
    let tmp = path.with_file_name(format!(
        ".temp-{}-{}",
        std::process::id(),
        COUNTER.fetch_add(1, Ordering::Relaxed)
    ));
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&tmp)?;
    let result = (|| {
        file.write_all(bytes)?;
        file.sync_all()?;
        // Sync can block past the end of a short certificate's lifetime.
        if !acceptable() {
            return Err(std::io::Error::other("stale candidate"));
        }
        fs::rename(&tmp, path)?;
        File::open(path.parent().unwrap())?.sync_all()
    })();
    if result.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    Ok(result?)
}

pub(super) fn load(path: &Path, host: &str) -> Result<Option<Leaf>, BoxError> {
    if !path.try_exists()? {
        return Ok(None);
    }
    private_file(path)?;
    let bytes = fs::read(path)?;
    Ok(Some(Leaf::parse(host, &bytes, &bytes)?).filter(Leaf::valid))
}

fn root(dir: &Path) -> Result<Issuer<'static, KeyPair>, BoxError> {
    let private = dir.join("root-key.pem");
    let public = dir.join("root.pem");
    if private.try_exists()? {
        private_file(&private)?;
        let bundle = fs::read_to_string(private)?;
        let (cert, key) = bundle.split_at(
            bundle
                .find("-----BEGIN PRIVATE KEY-----")
                .ok_or("invalid local root")?,
        );
        let key = KeyPair::from_pem(key)?;
        let der = CertificateDer::from_pem_slice(cert.as_bytes())?;
        let (_, parsed) =
            x509_parser::parse_x509_certificate(&der).map_err(|_| "invalid local root")?;
        if !parsed.is_ca()
            || !parsed.validity().is_valid()
            || parsed.public_key().subject_public_key.data.as_ref() != key.public_key_raw()
        {
            return Err("invalid local CA or key".into());
        }
        if !public.try_exists()? {
            save(&public, cert.as_bytes())?;
        } else if fs::read_to_string(public)? != cert {
            return Err("local trust anchor and key state disagree".into());
        }
        return Ok(Issuer::from_ca_cert_pem(cert, key)?);
    }
    if public.try_exists()? {
        return Err("missing local CA key".into());
    }
    let mut params = CertificateParams::new(Vec::new())?;
    params
        .distinguished_name
        .push(DnType::CommonName, "Kubio local CA");
    params.is_ca = IsCa::Ca(BasicConstraints::Constrained(0));
    params.key_usages = vec![KeyUsagePurpose::KeyCertSign, KeyUsagePurpose::CrlSign];
    let current = OffsetDateTime::now_utc();
    params.not_before = current - Duration::minutes(5);
    params.not_after = current + Duration::days(3650);
    let key = KeyPair::generate()?;
    let cert = params.self_signed(&key)?.pem();
    save(
        &private,
        format!("{cert}{}", key.serialize_pem()).as_bytes(),
    )?;
    save(&public, cert.as_bytes())?;
    Ok(Issuer::new(params, key))
}

type LocalJobs = HashMap<(PathBuf, String), Weak<Slot>>;

pub(super) fn subscribe(dir: &Path, host: &str) -> Result<Arc<Slot>, BoxError> {
    static JOBS: LazyLock<Mutex<LocalJobs>> = LazyLock::new(Mutex::default);
    let leaf = local_cert(dir, host)?;
    let id = (dir.to_owned(), host.to_owned());
    let mut jobs = JOBS.lock().unwrap();
    jobs.retain(|_, j| j.strong_count() > 0);
    // A long-lived slot may already have rotated its original leaf.
    if let Some(slot) = jobs.get(&id).and_then(Weak::upgrade)
        && slot
            .material
            .read()
            .unwrap()
            .leaf
            .as_ref()
            .is_some_and(|live| live.fingerprint == leaf.fingerprint)
    {
        return Ok(slot);
    }
    let slot = Slot::managed(Some(leaf), |state| {
        renew_local(dir.to_owned(), host.to_owned(), state)
    });
    jobs.insert(id, Arc::downgrade(&slot));
    Ok(slot)
}

fn local_cert(dir: &Path, host: &str) -> Result<Leaf, BoxError> {
    let _guard = lock(&dir.join("local.lock"))?;
    let names = dir.join("local");
    private_dir(&names)?;
    let path = names.join(host);
    let issuer = root(dir)?;
    let mut roots = rustls::RootCertStore::empty();
    roots.add(CertificateDer::from_pem_file(dir.join("root.pem"))?)?;
    if let Some(leaf) = load(&path, host)?
        && now() < leaf.renewal()
        && leaf.verify_chain(&roots).is_ok()
    {
        return Ok(leaf);
    }
    let mut params = CertificateParams::new(vec![host.into()])?;
    params.distinguished_name.push(DnType::CommonName, host);
    params.use_authority_key_identifier_extension = true;
    params.key_usages.push(KeyUsagePurpose::DigitalSignature);
    params
        .extended_key_usages
        .push(ExtendedKeyUsagePurpose::ServerAuth);
    let current = OffsetDateTime::now_utc();
    params.not_before = current - Duration::minutes(5);
    params.not_after = current + Duration::days(365);
    let key = KeyPair::generate()?;
    let pem = params.signed_by(&key, &issuer)?.pem() + &key.serialize_pem();
    let leaf = Leaf::parse(host, pem.as_bytes(), pem.as_bytes())?;
    leaf.verify_chain(&roots)?;
    save_if(&path, pem.as_bytes(), || leaf.valid())?;
    Ok(leaf)
}

pub(super) async fn renew_local(dir: PathBuf, host: String, state: Arc<RwLock<Material>>) {
    use std::time::Duration;
    use tokio::{task::spawn_blocking, time::sleep};
    loop {
        let due = state.read().unwrap().leaf.as_ref().unwrap().renewal();
        if due > now() {
            sleep(Duration::from_secs((due - now()).clamp(1, 3600) as u64)).await;
            continue;
        }
        let path = dir.clone();
        let name = host.clone();
        state.write().unwrap().begin();
        match spawn_blocking(move || local_cert(&path, &name)).await {
            Ok(Ok(leaf)) if leaf.valid() => {
                state.write().unwrap().publish(leaf);
            }
            _ => {
                state
                    .write()
                    .unwrap()
                    .failure("local", "renewal_failed", Some(300));
                super::monitor::error(
                    serde_json::json!({"event":"local_renewal_error","retry_seconds":300}),
                );
                sleep(Duration::from_secs(300)).await;
            }
        }
    }
}

#[test]
fn invalidated_during_sync_preserves_the_previous_file() {
    let base = std::env::temp_dir().join(format!(
        "kubio-save-{}-{}",
        std::process::id(),
        fastrand::u64(..)
    ));
    private_dir(&base).unwrap();
    let path = base.join("state");
    save(&path, b"previous").unwrap();
    assert!(save_if(&path, b"expired", || false).is_err());
    assert_eq!(fs::read(&path).unwrap(), b"previous");
    assert_eq!(base.read_dir().unwrap().count(), 1);
    fs::remove_dir_all(base).unwrap();
}
