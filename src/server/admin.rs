use super::*;
use crate::config;
use std::{
    fs::{self, File},
    os::unix::fs::{DirBuilderExt, FileTypeExt, MetadataExt, OpenOptionsExt, PermissionsExt},
    path::{Path, PathBuf},
    sync::atomic::Ordering::Relaxed,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, BufReader},
    net::{UnixListener, UnixStream},
};

fn socket(file: &Path) -> PathBuf {
    let mut name = file.file_name().unwrap_or_default().to_owned();
    name.push(".sock");
    file.with_file_name(".kubio").join(name)
}

// Linux sockaddr_un has 108 bytes for a NUL-terminated pathname. Resolve a
// deep configuration directory by descriptor while binding/connecting. The
// actual socket still lives in the same private, owner-only directory.
fn socket_alias(path: &Path) -> std::io::Result<(PathBuf, Option<File>)> {
    #[cfg(target_os = "linux")]
    if path.as_os_str().len() >= 108 {
        use std::os::fd::AsRawFd;
        let dir = File::open(path.parent().unwrap())?;
        let alias = PathBuf::from(format!("/proc/self/fd/{}", dir.as_raw_fd()))
            .join(path.file_name().unwrap());
        return Ok((alias, Some(dir)));
    }
    Ok((path.to_path_buf(), None))
}

struct Control {
    listener: UnixListener,
    path: PathBuf,
    _lock: File,
}

impl Control {
    fn bind(file: &Path) -> std::io::Result<Self> {
        let path = socket(file);
        let dir = path.parent().unwrap();
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(dir)?;
        let meta = dir.symlink_metadata()?;
        if !meta.is_dir()
            || meta.uid() != rustix::process::getuid().as_raw()
            || meta.mode() & 0o077 != 0
        {
            return Err(std::io::Error::other(
                "use a private .kubio directory (0700) owned by the server user",
            ));
        }
        let lock = File::options()
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .open(path.with_extension("lock"))?;
        lock.try_lock()
            .map_err(|_| std::io::Error::other("configuration already in use"))?;
        if let Ok(meta) = path.symlink_metadata() {
            if !meta.file_type().is_socket() {
                return Err(std::io::Error::other("control path occupied by non-socket"));
            }
            fs::remove_file(&path)?
        }
        let (alias, _directory) = socket_alias(&path)?;
        let listener = UnixListener::bind(alias)?;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600))?;
        Ok(Self {
            listener,
            path,
            _lock: lock,
        })
    }
}

impl Drop for Control {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.path);
    }
}

pub async fn command(file: &Path, command: &str) -> Result<(), String> {
    let reply = timeout(Duration::from_secs(30), async {
        let (alias, _directory) = socket_alias(&socket(file))?;
        let mut conn = UnixStream::connect(alias).await?;
        conn.write_all(format!("{command}\n").as_bytes()).await?;
        let mut text = String::new();
        conn.take(1024 * 1024).read_to_string(&mut text).await?;
        Ok::<_, std::io::Error>(text)
    })
    .await
    .map_err(|_| "control timed out")?
    .map_err(|e| format!("control socket: {e}"))?;
    if let Some(text) = reply.strip_prefix("OK\n") {
        print!("{text}");
        Ok(())
    } else {
        Err(reply.trim().to_owned())
    }
}

async fn prepare_tcp(
    next: SocketAddr,
    old: Option<SocketAddr>,
) -> Result<Option<TcpListener>, String> {
    if old == Some(next) {
        return Ok(None);
    }
    TcpListener::bind(next)
        .await
        .map(Some)
        .map_err(|e| format!("bind {next}: {e}"))
}

struct Listeners {
    http: CancellationToken,
    https: Option<CancellationToken>,
    #[cfg(feature = "http3")]
    quic: Option<crate::quic::Listener>,
}

impl Listeners {
    async fn reload(&mut self, file: &Path, state: &Arc<State>) -> Result<(), String> {
        let path = file.to_owned();
        let cfg = tokio::task::spawn_blocking(move || config::load(&path))
            .await
            .map_err(|_| "config reader failed")??;
        if cfg.limits != state.limits {
            return Err("server.limits change requires restart".into());
        }
        let old = state.live.load_full();
        let http = prepare_tcp(cfg.http, Some(old.config.http)).await?;
        let https = if let Some(addr) = cfg.https {
            prepare_tcp(addr, old.config.https).await?
        } else {
            None
        };
        let next = Arc::new(Generation::prepare(cfg).await?);
        #[cfg(feature = "http3")]
        let udp = crate::quic::prepare(&next, self.quic.as_ref())?;
        next.start();
        state.live.store(next.clone());
        old.retired.cancel();
        if let Some(listener) = http {
            self.http.cancel();
            self.http = serve_tcp(listener, false, state.clone());
        }
        if let Some(listener) = https {
            if let Some(old) = self.https.take() {
                old.cancel()
            }
            self.https = Some(serve_tcp(listener, true, state.clone()));
        } else if next.config.https.is_none()
            && let Some(old) = self.https.take()
        {
            old.cancel()
        }
        #[cfg(feature = "http3")]
        crate::quic::apply(&mut self.quic, udp, state);
        Ok(())
    }
}

impl State {
    fn report(&self, metrics: bool) -> String {
        let stats = &self.stats;
        let g = self.live.load();
        let mut fields = vec![
            (
                "runtime_tasks",
                tokio::runtime::Handle::current()
                    .metrics()
                    .num_alive_tasks() as u64,
            ),
            (
                "connections",
                (self.limits.connections - self.connections.available_permits()) as u64,
            ),
            (
                "active_requests",
                (self.limits.requests - self.requests.available_permits()) as u64,
            ),
            ("requests_total", stats.sequence.load(Relaxed)),
            ("bytes_total", stats.bytes.load(Relaxed)),
            ("rejected_total", stats.rejected.load(Relaxed)),
            ("log_dropped_total", stats.dropped.load(Relaxed)),
            ("reload_success_total", stats.reloaded.load(Relaxed)),
            ("reload_failure_total", stats.failed.load(Relaxed)),
            (
                "healthy_targets",
                g.config.pools.iter().map(|p| p.healthy() as u64).sum(),
            ),
            (
                "certificate_expires_seconds",
                g.tls.as_ref().map_or(0, |t| t.expires()),
            ),
        ];
        for (key, count) in ["aborted", "1xx", "2xx", "3xx", "4xx", "5xx"]
            .iter()
            .zip(&stats.status)
        {
            fields.push((key, count.load(Relaxed)));
        }
        let targets: Vec<Vec<bool>> = g
            .config
            .pools
            .iter()
            .map(|pool| pool.health().collect())
            .collect();
        if metrics {
            use std::fmt::Write;
            let mut out: String = fields
                .into_iter()
                .map(|(k, v)| format!("kubio_{k} {v}\n"))
                .collect();
            for (pool, health) in targets.iter().enumerate() {
                for (target, ok) in health.iter().enumerate() {
                    let _ = writeln!(
                        out,
                        r#"kubio_target_healthy{{pool="{pool}",target="{target}"}} {}"#,
                        u8::from(*ok)
                    );
                }
            }
            out
        } else {
            let mut map: std::collections::BTreeMap<_, _> = fields
                .into_iter()
                .map(|(k, v)| (k, serde_json::json!(v)))
                .collect();
            map.insert("targets", serde_json::json!(targets));
            format!("{}\n", serde_json::to_string(&map).unwrap())
        }
    }
}

pub async fn run(file: PathBuf) -> Result<(), String> {
    let cfg = config::load(&file)?;
    let limits = cfg.limits;
    let ctrl = Control::bind(&file).map_err(|e| format!("control socket: {e}"))?;
    let http = prepare_tcp(cfg.http, None).await?.unwrap();
    let https = if let Some(addr) = cfg.https {
        prepare_tcp(addr, None).await?
    } else {
        None
    };
    let g = Generation::prepare(cfg).await?;
    #[cfg(feature = "http3")]
    let udp = crate::quic::prepare(&g, None)?;
    let (log, mut rx) = mpsc::channel::<data::Log>(limits.log_buffer);
    std::thread::spawn(move || {
        use std::io::Write;
        while let Some(record) = rx.blocking_recv() {
            let _ = writeln!(
                std::io::stderr(),
                "{}",
                serde_json::to_string(&record).unwrap()
            );
        }
    });
    g.start();
    let state = Arc::new(State {
        live: ArcSwap::from_pointee(g),
        limits,
        connections: Arc::new(Semaphore::new(limits.connections)),
        requests: Arc::new(Semaphore::new(limits.requests)),
        shutdown: CancellationToken::new(),
        tasks: TaskTracker::new(),
        stats: Metrics::default(),
        log,
    });
    let mut listeners = Listeners {
        http: serve_tcp(http, false, state.clone()),
        https: https.map(|l| serve_tcp(l, true, state.clone())),
        #[cfg(feature = "http3")]
        quic: None,
    };
    #[cfg(feature = "http3")]
    crate::quic::apply(&mut listeners.quic, udp, &state);
    use tokio::signal::unix::{SignalKind, signal};
    let mut term = signal(SignalKind::terminate()).map_err(|e| e.to_string())?;
    let mut interrupt = signal(SignalKind::interrupt()).map_err(|e| e.to_string())?;
    loop {
        let conn = tokio::select! {
            _=term.recv()=>break,
            _=interrupt.recv()=>break,
            res=ctrl.listener.accept()=>res,
        };
        let Ok((mut conn, _)) = conn else {
            sleep(Duration::from_millis(100)).await;
            continue;
        };
        let mut cmd = String::new();
        let Ok(Ok(_)) = timeout(
            Duration::from_secs(2),
            BufReader::new((&mut conn).take(32)).read_line(&mut cmd),
        )
        .await
        else {
            continue;
        };
        let response = match cmd.trim() {
            "reload" => match listeners.reload(&file, &state).await {
                Ok(()) => {
                    state.stats.reloaded.fetch_add(1, Relaxed);
                    "OK\nreloaded\n".into()
                }
                Err(e) => {
                    state.stats.failed.fetch_add(1, Relaxed);
                    format!("{e}\n")
                }
            },
            "status" | "metrics" => format!("OK\n{}", state.report(cmd.trim() == "metrics")),
            "stop" => "OK\ndraining\n".into(),
            _ => "invalid command\n".into(),
        };
        let _ = timeout(Duration::from_secs(1), conn.write_all(response.as_bytes())).await;
        if cmd.trim() == "stop" {
            break;
        }
    }
    state.live.load().retired.cancel();
    state.shutdown.cancel();
    state.tasks.close();
    let _ = timeout(Duration::from_secs(limits.grace_s), state.tasks.wait()).await;
    Ok(())
}
