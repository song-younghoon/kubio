// M12 launcher for isolated copies only. No tasks, channels or locks here
// participate in accepting a connection or forwarding a request.
use futures_util::future::try_join_all;
use serde_json::{Value, json};
use std::{
    fs,
    net::SocketAddr,
    path::PathBuf,
    sync::Mutex,
    thread::{self, ThreadId},
    time::Duration,
};
use tokio::{
    net::TcpListener,
    runtime::{Builder, Handle, Runtime},
    signal::unix::{SignalKind, signal},
    sync::oneshot,
    time::{sleep, timeout},
};
use tokio_util::sync::CancellationToken;

// Record all live Tokio threads, then select only execution workers by the
// scheduler's Rust thread IDs. A blocking thread can have the very same name.
struct Thread {
    id: ThreadId,
    tid: u32,
    allowed: String,
}
static LIVE: Mutex<Vec<Thread>> = Mutex::new(Vec::new());

fn runtime(workers: usize) -> Result<Runtime, String> {
    let rt = Builder::new_multi_thread()
        .worker_threads(workers)
        .enable_all()
        .on_thread_start(|| {
            let status = fs::read_to_string("/proc/thread-self/status").unwrap();
            let field = |name| {
                status
                    .lines()
                    .find_map(|s| s.strip_prefix(name))
                    .unwrap()
                    .trim()
            };
            LIVE.lock().unwrap().push(Thread {
                id: thread::current().id(),
                tid: field("Pid:").parse().unwrap(),
                allowed: field("Cpus_allowed_list:").to_owned(),
            });
        })
        .on_thread_stop(|| {
            let id = thread::current().id();
            LIVE.lock().unwrap().retain(|t| t.id != id);
        })
        .build()
        .map_err(|e| e.to_string())?;
    if rt.metrics().num_workers() != workers {
        return Err("wrong execution worker count".into());
    }
    Ok(rt)
}

fn workers(rt: &Runtime) -> Option<Vec<Value>> {
    let metrics = rt.metrics();
    let live = LIVE.lock().unwrap();
    (0..metrics.num_workers())
        .map(|index| {
            let id = metrics.worker_thread_id(index)?;
            let t = live.iter().find(|t| t.id == id)?;
            Some(json!({
                "index": index, "tid": t.tid, "rust_id": format!("{id:?}"),
                "allowed": t.allowed
            }))
        })
        .collect()
}

fn snapshot(runtimes: &[Runtime]) -> Option<Vec<Value>> {
    runtimes
        .iter()
        .map(|rt| {
            let ids = workers(rt)?;
            Some(json!({
                "id": rt.handle().id().to_string(), "num_workers": ids.len(),
                "num_blocking_threads": rt.metrics().num_blocking_threads(), "workers": ids
            }))
        })
        .collect()
}

fn publish(name: &str, mode: &str, sets: &[Value], runtimes: &[Value]) -> std::io::Result<()> {
    let data = json!({"pid": std::process::id(), "mode": mode, "sets": sets, "runtimes": runtimes});
    let tmp = "identity.tmp";
    serde_json::to_writer(fs::File::create_new(tmp)?, &data)?;
    fs::rename(tmp, name)
}

struct Prepared {
    runtime: String,
    http: SocketAddr,
    https: Option<SocketAddr>,
}

pub struct Gate {
    prepared: oneshot::Sender<Prepared>,
    start: CancellationToken,
    stop: CancellationToken,
}

impl Gate {
    // Called by server::run on the owning runtime, after fallible preparation
    // and before starting health checks or accepting the first connection.
    pub async fn ready(
        self,
        http: &TcpListener,
        https: Option<&TcpListener>,
    ) -> Result<Option<CancellationToken>, String> {
        let info = Prepared {
            runtime: Handle::current().id().to_string(),
            http: http.local_addr().map_err(|e| e.to_string())?,
            https: https
                .map(TcpListener::local_addr)
                .transpose()
                .map_err(|e| e.to_string())?,
        };
        if self.prepared.send(info).is_err() {
            return Ok(None);
        }
        tokio::select! {
            _ = self.stop.cancelled() => Ok(None),
            _ = self.start.cancelled() => Ok(Some(self.stop)),
        }
    }
}

async fn supervise(mode: &str, files: Vec<PathBuf>, runtimes: &[Runtime]) -> Result<(), String> {
    let mut term = signal(SignalKind::terminate()).map_err(|e| e.to_string())?;
    let mut interrupt = signal(SignalKind::interrupt()).map_err(|e| e.to_string())?;
    let start = CancellationToken::new();
    let stop = CancellationToken::new();
    let mut tasks = Vec::new();
    let mut receivers = Vec::new();
    for (index, file) in files.iter().enumerate() {
        let (prepared, rx) = oneshot::channel();
        receivers.push(rx);
        let gate = Gate {
            prepared,
            start: start.clone(),
            stop: stop.clone(),
        };
        let guard = stop.clone().drop_guard();
        let file = file.clone();
        let rt = &runtimes[index % runtimes.len()];
        tasks.push(rt.spawn(async move {
            // Cancel every peer even if this set panics or fails to bind.
            let _guard = guard;
            crate::server::run(file, gate).await
        }));
    }

    let mut sets = Vec::new();
    let mut initial = None;
    let mut result = tokio::select! {
        _ = term.recv() => Ok(()),
        _ = interrupt.recv() => Ok(()),
        result = async {
            let ready = try_join_all(receivers).await.map_err(|_| "set preparation failed")?;
            for (index, info) in ready.into_iter().enumerate() {
                if info.runtime != runtimes[index % runtimes.len()].handle().id().to_string() {
                    return Err("wrong runtime for set".to_owned());
                }
                sets.push(json!({
                    "index": index, "runtime": info.runtime, "config": files[index],
                    "http": info.http, "https": info.https,
                }));
            }
            // Runtime::build can return before the second worker is registered.
            let ids = timeout(Duration::from_secs(1), async {
                loop {
                    if let Some(ids) = snapshot(runtimes) {
                        return ids;
                    }
                    sleep(Duration::from_millis(1)).await;
                }
            }).await.map_err(|_| "worker identity timeout")?;
            publish("identity.json", mode, &sets, &ids).map_err(|e| e.to_string())?;
            initial = Some(ids);
            start.cancel();
            stop.cancelled().await;
            Ok(())
        } => result,
    };
    stop.cancel();
    for task in tasks {
        // Join all sets on every exit, preserving the underlying bind error.
        let outcome = task.await.unwrap_or_else(|e| Err(e.to_string()));
        result = outcome.and(result);
    }
    result?;
    if let Some(initial) = initial {
        let end = snapshot(runtimes).ok_or("worker disappeared")?;
        publish("identity-final.json", mode, &sets, &end).map_err(|e| e.to_string())?;
        if initial
            .iter()
            .zip(end)
            .any(|(a, b)| a["workers"] != b["workers"])
        {
            return Err("runtime worker changed".into());
        }
        #[cfg(feature = "m12-track")]
        crate::m12_diag::save();
    }
    Ok(())
}

pub fn launch(mode: &str, paths: &[String]) -> Result<(), String> {
    let (count, workers) = match (mode, paths.len()) {
        ("A", 1) | ("S", 2) => (1, 2),
        ("R", 2) => (2, 1),
        ("C", 1) => (1, 1),
        _ => return Err("expected A/C with one config or S/R with two".into()),
    };
    let files = paths
        .iter()
        .map(std::path::absolute)
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| e.to_string())?;
    crate::tls::install_client_provider()?;
    let runtimes = (0..count)
        .map(|_| runtime(workers))
        .collect::<Result<Vec<_>, _>>()?;
    // Only the main thread drives the process supervisor. Every server,
    // including A and C, runs in a task spawned on the selected runtime.
    runtimes[0].block_on(supervise(mode, files, &runtimes))
}
