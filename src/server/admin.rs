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

async fn read_reply(
    reader: impl tokio::io::AsyncRead + Unpin,
    report: bool,
) -> std::io::Result<String> {
    let limit = if report { 4 } else { 1 } * 1024 * 1024;
    let mut text = String::new();
    reader.take(limit + 1).read_to_string(&mut text).await?;
    if text.len() as u64 > limit {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            "control response exceeds size limit",
        ));
    }
    Ok(text)
}

pub async fn command(file: &Path, command: &str) -> Result<(), String> {
    print!("{}", request(file, command).await?);
    Ok(())
}

pub async fn request(file: &Path, command: &str) -> Result<String, String> {
    let reply = timeout(Duration::from_secs(30), async {
        let (alias, _directory) = socket_alias(&socket(file))?;
        let mut conn = UnixStream::connect(alias).await?;
        conn.write_all(format!("{command}\n").as_bytes()).await?;
        read_reply(conn, matches!(command, "metrics" | "status")).await
    })
    .await
    .map_err(|_| "control timed out")?
    .map_err(|e| format!("control socket: {e}"))?;
    if let Some(text) = reply.strip_prefix("OK\n") {
        Ok(text.to_owned())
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
        let mut next = Generation::prepare(cfg).await?;
        next.id = old.id + 1;
        let next = Arc::new(next);
        #[cfg(feature = "http3")]
        let udp = crate::quic::prepare(&next, self.quic.as_ref())?;
        // No await, fallible preparation or second writer past this point.
        let mut history = state.generations.lock().unwrap();
        if state.deadline.get().is_some() {
            return Err("draining".into());
        }
        history.prune();
        if history.0.len() >= 64 {
            return Err("too many retiring generations".into());
        }
        for (idx, name) in next.config.pool_names.iter().enumerate() {
            if let Ok(prev) = old.config.pool_names.binary_search(name) {
                next.config.pools[idx].inherit_exclusions(&old.config.pools[prev]);
            }
        }
        state.certificates.install(
            next.id,
            next.tls.as_deref(),
            &next.config.site_names,
            next.config.certificate_alerts,
            || {
                next.start(&state.counters);
                state.live.store(next.clone());
            },
        );
        state.stats.reloaded.fetch_add(1, Relaxed);
        state.stats.last_reload.store(unix_seconds(), Relaxed);
        old.retire();
        history.0.push(observe::Old {
            slots: old
                .config
                .pools
                .iter()
                .flat_map(|p| p.retired_slots())
                .collect(),
            token: Arc::downgrade(&old.retired),
            pools: old.config.pools.iter().map(Arc::downgrade).collect(),
        });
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
        let mut history = self.generations.lock().unwrap();
        history.prune();
        let g = self.live.load_full();
        let retired = history.0.len();
        // A response can outlive its pool. Leases retain the slots independently.
        let old_in_use = history
            .0
            .iter()
            .flat_map(|old| &old.slots)
            .filter_map(|(slot, max)| slot.upgrade().map(|s| max - s.available_permits()))
            .sum::<usize>();
        let mut pools = g.config.pools.clone();
        pools.extend(
            history
                .0
                .iter()
                .flat_map(|old| old.pools.iter().filter_map(std::sync::Weak::upgrade)),
        );
        let draining = self.deadline.get().is_some();
        let reloaded = stats.reloaded.load(Relaxed);
        let last = stats.last_reload.load(Relaxed);
        let ids = metrics.then(|| self.certificates.identities(&g.config.site_names));
        drop(history);
        let certificates = tls::inventory(
            g.tls.as_deref(),
            &g.config.site_names,
            g.config.certificate_alerts,
        );
        let active = self.limits.requests - self.requests.available_permits();
        let busy = stats.busy.load(Relaxed);
        let connections = (self.limits.connections - self.connections.available_permits()) as u64;
        // Use the same active target snapshot for eligibility, progress and
        // reason. Passive-only exclusions still expire on a health read.
        let probes: Vec<_> = g
            .config
            .pools
            .iter()
            .map(|pool| {
                pool.probe_limits()
                    .map(|limits| (limits, pool.probe_snapshots().collect::<Vec<_>>()))
            })
            .collect();
        let passive: Vec<_> = g
            .config
            .pools
            .iter()
            .zip(&probes)
            .map(|(pool, rows)| pool.passive_report(rows.as_ref().map(|(_, r)| r.as_slice())))
            .collect();
        let targets: Vec<Vec<bool>> = g
            .config
            .pools
            .iter()
            .zip(&probes)
            .zip(&passive)
            .map(|((pool, records), window)| match (records, window) {
                (Some((_, rows)), _) => rows.iter().map(|r| r.healthy).collect(),
                (_, Some(w)) => w
                    .targets
                    .iter()
                    .map(|r| r.active_up && !r.excluded)
                    .collect(),
                _ => pool.health().collect(),
            })
            .collect();
        let total = targets.iter().map(Vec::len).sum::<usize>();
        let healthy = targets.iter().flatten().filter(|t| **t).count();
        let state = if draining {
            "draining"
        } else if healthy == total {
            "ready"
        } else if healthy == 0 {
            "unavailable"
        } else {
            "degraded"
        };

        let mut fields = vec![
            ("live", 1),
            ("ready", u64::from(!draining)),
            ("generation", g.id),
            ("retired_generations", retired as u64),
            ("draining", u64::from(draining)),
            ("drain_pending", if draining { active as u64 } else { 0 }),
            (
                "drain_completed_total",
                stats.requests.completed.load(Relaxed),
            ),
            ("drain_forced_total", stats.requests.forced.load(Relaxed)),
            ("retired_aborted_total", stats.expired.load(Relaxed)),
            ("ws_timeout_total", stats.ws_timeouts.load(Relaxed)),
            ("last_reload_seconds", last),
            ("busy_connections", busy),
            ("idle_connections", connections.saturating_sub(busy)),
            ("connection_refused_total", stats.refused.load(Relaxed)),
            ("cancelled_total", stats.cancelled.load(Relaxed)),
            ("timeouts_total", stats.timeouts.load(Relaxed)),
            ("body_errors_total", stats.body_errors.load(Relaxed)),
            (
                "upstream_in_use",
                (old_in_use + g.config.pools.iter().map(|p| p.in_use()).sum::<usize>()) as u64,
            ),
            (
                "upstream_waiting",
                pools.iter().map(|p| p.waiting() as u64).sum(),
            ),
            ("pools", pools.len() as u64),
            ("target_count", total as u64),
            (
                "runtime_tasks",
                tokio::runtime::Handle::current()
                    .metrics()
                    .num_alive_tasks() as u64,
            ),
            ("connections", connections),
            ("active_requests", active as u64),
            ("auth_jobs_active", crate::route::auth_jobs_active()),
            ("requests_total", stats.sequence.load(Relaxed)),
            ("bytes_total", stats.bytes.load(Relaxed)),
            ("rejected_total", stats.rejected.load(Relaxed)),
            ("log_dropped_total", stats.dropped.load(Relaxed)),
            ("reload_success_total", reloaded),
            ("reload_failure_total", stats.failed.load(Relaxed)),
            ("healthy_targets", healthy as u64),
            ("certificate_expires_seconds", tls::earliest(&certificates)),
        ];
        let mut completed = 0;
        for (key, count) in ["aborted", "1xx", "2xx", "3xx", "4xx", "5xx"]
            .iter()
            .zip(&stats.status)
        {
            let value = count.load(Relaxed);
            fields.push((key, value));
            completed += value;
        }
        fields.push(("completed_total", completed));
        fields.extend(self.counters.fields());
        let mut fields: Vec<_> = fields.into_iter().map(|(k, v)| (k.to_owned(), v)).collect();
        for (name, d) in self.kinds() {
            fields.push((format!("active_{name}"), d.active.load(Relaxed)));
            fields.push((
                format!("drain_{name}_completed_total"),
                d.completed.load(Relaxed),
            ));
            fields.push((format!("drain_{name}_forced_total"), d.forced.load(Relaxed)));
        }
        if metrics {
            use std::fmt::Write;
            let mut out: String = fields
                .into_iter()
                .map(|(k, v)| {
                    let ty = if k.ends_with("_total") || k.ends_with("xx") || k == "aborted" {
                        "counter"
                    } else {
                        "gauge"
                    };
                    format!("# TYPE kubio_{k} {ty}\nkubio_{k} {v}\n")
                })
                .collect();
            tls::metrics(&mut out, &certificates);
            tls::assignments(&mut out, &certificates, ids.as_deref().unwrap());
            self.certificates.metrics(&mut out);
            let h = "kubio_request_duration_microseconds";
            let _ = writeln!(out, "# TYPE {h} histogram");
            let mut n = 0;
            for (i, b) in stats.duration.iter().enumerate() {
                let le = observe::BUCKETS
                    .get(i)
                    .map_or_else(|| "+Inf".into(), u64::to_string);
                n += b.load(Relaxed);
                let _ = writeln!(out, r#"{h}_bucket{{le="{le}"}} {n}"#);
            }
            let _ = writeln!(
                out,
                "{h}_count {n}\n{h}_sum {}",
                stats.elapsed.load(Relaxed)
            );
            let _ = writeln!(out, "# TYPE kubio_target_healthy gauge");
            for (pool, health) in targets.iter().enumerate() {
                for (target, ok) in health.iter().enumerate() {
                    let _ = writeln!(
                        out,
                        r#"kubio_target_healthy{{pool="{pool}",target="{target}"}} {}"#,
                        u8::from(*ok)
                    );
                }
            }
            for name in [
                "passive_failures",
                "passive_excluded",
                "passive_remaining_ms",
                "passive_max_fails",
                "active_up",
            ] {
                let _ = writeln!(out, "# TYPE kubio_target_{name} gauge");
                for (pool, window) in passive.iter().enumerate() {
                    let Some(w) = window else { continue };
                    for (target, r) in w.targets.iter().enumerate() {
                        let value = match name {
                            "passive_failures" => r.failures as u64,
                            "passive_excluded" => u64::from(r.excluded),
                            "passive_remaining_ms" => r.remaining_ms,
                            "passive_max_fails" => w.max_fails as u64,
                            _ => u64::from(r.active_up),
                        };
                        let _ = writeln!(
                            out,
                            r#"kubio_target_{name}{{pool="{pool}",target="{target}"}} {value}"#
                        );
                    }
                }
            }
            // Each Prometheus family must stay together, from TYPE to its last sample.
            for (name, successes) in [("pool_health_passes", true), ("pool_health_fails", false)] {
                let _ = writeln!(out, "# TYPE kubio_{name} gauge");
                for (pool, records) in probes.iter().enumerate() {
                    if let Some((limits, _)) = records {
                        let value = if successes {
                            limits.passes
                        } else {
                            limits.fails
                        };
                        let _ = writeln!(out, r#"kubio_{name}{{pool="{pool}"}} {value}"#);
                    }
                }
            }
            let _ = writeln!(out, "# TYPE kubio_pool_health_counting_caddy_2_11_9 gauge");
            for (pool, records) in probes.iter().enumerate() {
                if let Some((limits, _)) = records {
                    let _ = writeln!(
                        out,
                        r#"kubio_pool_health_counting_caddy_2_11_9{{pool="{pool}"}} {}"#,
                        u8::from(limits.caddy_counting())
                    );
                }
            }
            for name in [
                "target_consecutive_probe_failures",
                "target_consecutive_probe_successes",
                "target_probe_progress",
            ] {
                let _ = writeln!(out, "# TYPE kubio_{name} gauge");
                for (pool, records) in probes.iter().enumerate() {
                    for target in 0..targets[pool].len() {
                        let row = records.as_ref().map(|(_, rows)| &rows[target]);
                        let value = match (name, row) {
                            ("target_consecutive_probe_failures", r) => r.map_or(0, |r| r.failures),
                            ("target_consecutive_probe_successes", Some(r)) => r.successes,
                            ("target_probe_progress", Some(r)) => u64::from(r.progress),
                            _ => continue,
                        };
                        let _ = writeln!(
                            out,
                            r#"kubio_{name}{{pool="{pool}",target="{target}"}} {value}"#
                        );
                    }
                }
            }
            let _ = writeln!(
                out,
                "# TYPE kubio_certificate_snapshot_complete gauge\nkubio_certificate_snapshot_complete {}",
                u8::from(!draining)
            );
            out
        } else {
            let mut map: std::collections::BTreeMap<_, _> = fields
                .into_iter()
                .map(|(k, v)| (k, serde_json::json!(v)))
                .collect();
            map.insert("certificates".into(), serde_json::json!(certificates));
            map.insert("state".into(), serde_json::json!(state));
            map.insert("targets".into(), serde_json::json!(targets));
            map.insert("passive_policies".into(), serde_json::json!(passive));
            let policies = probes
                .into_iter()
                .map(|records| {
                    let Some((limits, rows)) = records else {
                        return serde_json::Value::Null;
                    };
                    let reports = rows
                        .into_iter()
                        .map(|r| {
                            serde_json::json!({
                                "successes": r.successes, "failures": r.failures,
                                "progress": r.progress, "transition": r.transition
                            })
                        })
                        .collect::<Vec<_>>();
                    serde_json::json!({
                        "passes": limits.passes, "fails": limits.fails,
                        "health_counting": limits.counting, "targets": reports
                    })
                })
                .collect();
            map.insert("probe_policies".into(), serde_json::Value::Array(policies));
            format!("{}\n", serde_json::to_string(&map).unwrap())
        }
    }
}

fn unix_seconds() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

impl State {
    fn drain(&self) {
        let _lock = self.generations.lock().unwrap();
        if self
            .deadline
            .set(tokio::time::Instant::now() + Duration::from_secs(self.limits.grace_s))
            .is_ok()
        {
            self.live.load().retire();
            self.shutdown.cancel();
            self.tasks.close();
        }
    }

    async fn finish(&self) {
        self.shutdown.cancelled().await;
        let deadline = *self.deadline.get().unwrap();
        if tokio::time::timeout_at(deadline, self.tasks.wait())
            .await
            .is_err()
        {
            self.force.cancel();
            let _ =
                tokio::time::timeout_at(deadline + Duration::from_millis(75), self.tasks.wait())
                    .await;
        }
        let mut kinds = serde_json::Map::new();
        for (name, d) in self.kinds() {
            kinds.insert(
                name.into(),
                serde_json::json!({"completed":d.completed.load(Relaxed),
                "forced":d.forced.load(Relaxed),"pending":d.active.load(Relaxed)}),
            );
        }
        let summary = data::Log::Event(serde_json::json!({
            "event":"shutdown","generation":self.live.load().id,
            "forced":self.stats.requests.forced.load(Relaxed),
            "completed":self.stats.requests.completed.load(Relaxed),
            "pending":self.limits.requests-self.requests.available_permits(),
            "tasks":self.tasks.len(),"streams":kinds,
            "requests_total":self.stats.sequence.load(Relaxed),
            "completed_total":self.stats.status.iter().map(|v|v.load(Relaxed)).sum::<u64>(),
            "log_dropped_total":self.stats.dropped.load(Relaxed)
        }));
        let _ = timeout(Duration::from_millis(100), async {
            let (tx, rx) = tokio::sync::oneshot::channel();
            let _ = self.log.send(summary).await;
            let _ = self.log.send(data::Log::Flush(tx)).await;
            let _ = rx.await;
        })
        .await;
    }
}

async fn read(conn: &mut UnixStream) -> Option<String> {
    let mut cmd = String::new();
    timeout(
        Duration::from_secs(2),
        BufReader::new(conn.take(32)).read_line(&mut cmd),
    )
    .await
    .ok()?
    .ok()?;
    Some(cmd)
}

async fn manage(
    mut conn: UnixStream,
    listeners: Arc<tokio::sync::Mutex<Listeners>>,
    file: Arc<PathBuf>,
    state: Arc<State>,
) {
    let Some(cmd) = read(&mut conn).await else {
        return;
    };
    let response = match cmd.trim() {
        "reload" => {
            let reload = async {
                let mut lock = listeners.lock().await;
                let result = tokio::select! {
                    biased;
                    _=state.shutdown.cancelled()=>Err("draining".to_string()),
                    result=lock.reload(&file,&state)=>result,
                };
                (lock, result)
            };
            let (_lock, result) = tokio::select! {
                biased;
                _=state.shutdown.cancelled()=>(None,Err("draining".to_string())),
                (lock,result)=reload=>(Some(lock),result),
            };
            let reason = match result.as_ref().err().map(String::as_str) {
                None => "applied",
                Some("draining") => "draining",
                Some(e) if e.contains("bind ") => "listener",
                Some(e) if e.contains("restart") => "restart",
                Some(_) => "preparation",
            };
            if result.is_err() {
                state.stats.failed.fetch_add(1, Relaxed);
            }
            state.event(serde_json::json!({"event":"reload","generation":state.live.load().id,"success":result.is_ok(),"reason":reason}));
            match result {
                Ok(()) => "OK\nreloaded\n".into(),
                Err(e) => format!("{e}\n"),
            }
        }
        "cert reload" => {
            let apply = async {
                // No other writer may replace the routing generation while we stage keys.
                let _writer = listeners.lock().await;
                let current = state.live.load_full();
                let mut changed = 0;
                if let Some(service) = &current.tls {
                    let candidate = service.prepare_manual().await?;
                    let _guard = state.generations.lock().unwrap();
                    if state.deadline.get().is_some() || !Arc::ptr_eq(&current, &state.live.load())
                    {
                        return Err("inactive generation".to_owned());
                    }
                    changed = state
                        .certificates
                        .manual(service, || service.publish_manual(candidate))?;
                }
                Ok(serde_json::json!({"generation": current.id,"changed":changed}))
            };
            let result = tokio::select! {
                biased;
                _=state.shutdown.cancelled()=>Err("draining".to_owned()),
                result=apply=>result,
            };
            state.event(serde_json::json!({"event":"certificate_reload","success":result.is_ok()}));
            match result {
                Ok(report) => format!("OK\n{report}\n"),
                Err(error) => format!("{error}\n"),
            }
        }
        "cert events" => state.certificates.events(),
        "status" | "metrics" => format!("OK\n{}", state.report(cmd.trim() == "metrics")),
        "stop" => {
            state.drain();
            "OK\ndraining\n".into()
        }
        _ => "invalid command\n".into(),
    };
    let _ = timeout(Duration::from_secs(1), conn.write_all(response.as_bytes())).await;
}

pub async fn run(file: PathBuf) -> Result<(), String> {
    use tokio::signal::unix::{SignalKind, signal};
    let mut term = signal(SignalKind::terminate()).map_err(|e| e.to_string())?;
    let mut interrupt = signal(SignalKind::interrupt()).map_err(|e| e.to_string())?;
    let ctrl = Control::bind(&file).map_err(|e| format!("control socket: {e}"))?;
    let file = Arc::new(file);
    let path = file.clone();
    let prepare = async move {
        let cfg = tokio::task::spawn_blocking(move || config::load(&path))
            .await
            .map_err(|_| "config reader failed")??;
        let http = prepare_tcp(cfg.http, None).await?.unwrap();
        let https = if let Some(addr) = cfg.https {
            prepare_tcp(addr, None).await?
        } else {
            None
        };
        Ok::<_, String>((Generation::prepare(cfg).await?, http, https))
    };
    tokio::pin!(prepare);
    let mut jobs = tokio::task::JoinSet::new();
    let (g, http, https) = loop {
        tokio::select! {
            biased;
            _=term.recv()=>return Ok(()),
            _=interrupt.recv()=>return Ok(()),
            prepared=&mut prepare=>break prepared?,
            Some(_)=jobs.join_next()=>{},
            Ok((mut conn,_))=ctrl.listener.accept(), if jobs.len()<16=>{
                jobs.spawn(async move{
                    let Some(cmd)=read(&mut conn).await else{return};
                    let value=match cmd.trim(){
                        "status"=>"OK\n{\"state\":\"starting\",\"live\":1,\"ready\":0,\"generation\":0,\"draining\":0}\n",
                        "metrics"=>"OK\nkubio_live 1\nkubio_ready 0\nkubio_generation 0\nkubio_draining 0\n",
                        _=>"starting\n",
                    };
                    let _=conn.write_all(value.as_bytes()).await;
                });
            }
        }
    };
    let limits = g.config.limits;
    #[cfg(feature = "http3")]
    let udp = crate::quic::prepare(&g, None)?;
    let (log, mut rx) = mpsc::channel::<data::Log>(limits.log_buffer);
    let _ = observe::EVENTS.set(log.downgrade());
    let epoch = std::time::Instant::now();
    std::thread::spawn(move || {
        use std::io::Write;
        while let Some(mut record) = rx.blocking_recv() {
            match &mut record {
                data::Log::Flush(_) => {
                    if let data::Log::Flush(done) = record {
                        let _ = done.send(());
                    }
                    continue;
                }
                data::Log::Event(value) | data::Log::Certificate { value, .. } => {
                    value["uptime_us"] = (epoch.elapsed().as_micros() as u64).into()
                }
                _ => {}
            }
            if let data::Log::Certificate { queued, .. } = &record {
                tls::write_started(*queued);
            }
            let written = writeln!(
                std::io::stderr(),
                "{}",
                serde_json::to_string(&record).unwrap()
            );
            if let data::Log::Certificate { queued, .. } = record {
                tls::write_finished(queued.elapsed(), written.is_ok());
            }
        }
    });
    let counters = Arc::default();
    let certificates = Arc::new(tls::Monitor::default());
    certificates.install(
        g.id,
        g.tls.as_deref(),
        &g.config.site_names,
        g.config.certificate_alerts,
        || {},
    );
    g.start(&counters);
    let state = Arc::new(State {
        live: ArcSwap::from_pointee(g),
        certificates,
        limits,
        connections: Arc::new(Semaphore::new(limits.connections)),
        requests: crate::lifetime::Slots::new(limits.requests),
        shutdown: CancellationToken::new(),
        force: CancellationToken::new(),
        tasks: TaskTracker::new(),
        generations: Default::default(),
        deadline: Default::default(),
        counters,
        stats: Metrics::default(),
        log,
    });
    state
        .tasks
        .spawn(state.certificates.clone().run(state.shutdown.clone()));
    let listeners = Listeners {
        http: serve_tcp(http, false, state.clone()),
        https: https.map(|l| serve_tcp(l, true, state.clone())),
        #[cfg(feature = "http3")]
        quic: None,
    };
    #[cfg(feature = "http3")]
    let listeners = {
        let mut listeners = listeners;
        crate::quic::apply(&mut listeners.quic, udp, &state);
        listeners
    };
    let listeners = Arc::new(tokio::sync::Mutex::new(listeners));
    let end = state.finish();
    tokio::pin!(end);
    loop {
        tokio::select! {
            biased;
            _=term.recv()=>state.drain(),
            _=interrupt.recv()=>state.drain(),
            _=&mut end=>break,
            Some(_)=jobs.join_next()=>{},
            result=ctrl.listener.accept(), if jobs.len()<16=>{
                match result {
                    Ok((conn,_))=>{jobs.spawn(manage(conn,listeners.clone(),file.clone(),state.clone()));}
                    Err(_)=>sleep(Duration::from_millis(20)).await,
                }
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn large_metrics_are_complete_or_rejected() {
        let data = vec![b'x'; 4 * 1024 * 1024 + 1];
        let large = &data[..1024 * 1024 + 1];
        assert_eq!(read_reply(large, true).await.unwrap().len(), large.len());
        for (input, metrics) in [(large, false), (data.as_slice(), true)] {
            assert_eq!(
                read_reply(input, metrics).await.unwrap_err().kind(),
                std::io::ErrorKind::InvalidData
            );
        }
    }
}
