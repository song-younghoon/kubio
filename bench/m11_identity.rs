// Temporary M11 runtime observer. No task hooks or request counters in score11.
// The external controller changes masks using the Linux TIDs in these snapshots.
use serde_json::json;
use std::{
    fs,
    path::PathBuf,
    sync::Mutex,
    thread::{self, ThreadId},
    time::{Duration, Instant},
};
use tokio::runtime::{Builder, RuntimeMetrics};

struct Start {
    thread: ThreadId,
    tid: u32,
    allowed: String,
}

static STARTED: Mutex<Vec<Start>> = Mutex::new(Vec::new());
static STOPPED: Mutex<Vec<ThreadId>> = Mutex::new(Vec::new());

fn record_start() {
    // Log all Tokio threads, including transient blocking threads. The mask
    // here is the one inherited at creation, before controller intervention.
    let status = fs::read_to_string("/proc/thread-self/status").unwrap();
    let field = |key: &str| {
        status
            .lines()
            .find_map(|line| line.strip_prefix(key))
            .unwrap()
            .trim()
    };
    STARTED.lock().unwrap().push(Start {
        thread: thread::current().id(),
        tid: field("Pid:").parse().unwrap(),
        allowed: field("Cpus_allowed_list:").to_owned(),
    });
    #[cfg(feature = "m11-track")]
    crate::workers::thread_started();
}

pub fn configure(rt: &mut Builder) -> Result<(), String> {
    let n = match std::env::var("KUBIO_M11_WORKERS").as_deref() {
        Ok("1") => 1,
        Ok("2") => 2,
        _ => return Err("expected KUBIO_M11_WORKERS=1 or 2".to_owned()),
    };
    rt.worker_threads(n)
        .on_thread_start(record_start)
        .on_thread_stop(|| {
            STOPPED.lock().unwrap().push(thread::current().id());
        });
    Ok(())
}

// The runtime may not have assigned all worker thread IDs immediately after
// build(). Never infer indices from thread creation order or names.
fn mapping(metrics: &RuntimeMetrics) -> Option<Vec<ThreadId>> {
    (0..metrics.num_workers())
        .map(|i| metrics.worker_thread_id(i))
        .collect()
}

fn publish(metrics: &RuntimeMetrics, initial: &[ThreadId], seq: u64, name: &str) {
    assert_eq!(
        mapping(metrics).as_deref(),
        Some(initial),
        "runtime worker changed"
    );
    let started = STARTED.lock().unwrap();
    let stopped = STOPPED.lock().unwrap();
    let workers: Vec<_> = initial
        .iter()
        .enumerate()
        .map(|(index, id)| {
            assert!(!stopped.contains(id), "worker stopped");
            let entry = started.iter().find(|e| e.thread == *id).unwrap();
            json!({"index":index,"tid":entry.tid,"rust_id":format!("{id:?}")})
        })
        .collect();
    let history: Vec<_> = started
        .iter()
        .map(|e| json!({"tid":e.tid,"rust_id":format!("{:?}",e.thread),"allowed":e.allowed}))
        .collect();
    let exits: Vec<_> = stopped.iter().map(|id| format!("{id:?}")).collect();
    drop(stopped);
    drop(started);
    let data = json!({
        "pid":std::process::id(), "seq":seq,
        "num_workers":metrics.num_workers(),
        "num_blocking_threads":metrics.num_blocking_threads(),
        "workers":workers, "started":history, "stopped":exits
    });
    let temp = "identity.tmp";
    serde_json::to_writer(fs::File::create_new(temp).unwrap(), &data).unwrap();
    fs::rename(temp, name).unwrap();
}

pub async fn run(file: PathBuf, metrics: RuntimeMetrics) -> Result<(), String> {
    let deadline = Instant::now() + Duration::from_secs(1);
    let ids = loop {
        if let Some(ids) = mapping(&metrics) {
            break ids;
        }
        if Instant::now() > deadline {
            return Err("Tokio worker identity timeout".to_owned());
        }
        tokio::time::sleep(Duration::from_millis(1)).await;
    };
    let mut seq = 1;
    publish(&metrics, &ids, seq, "identity.json");
    let server = crate::server::run(file);
    tokio::pin!(server);
    let result = loop {
        // This future is driven by Runtime::block_on on the main thread.
        tokio::select! {
            result = &mut server => break result,
            _ = tokio::time::sleep(Duration::from_millis(500)) => {
                seq += 1;
                publish(&metrics, &ids, seq, "identity.json");
            }
        }
    };
    publish(&metrics, &ids, seq + 1, "identity-final.json");
    #[cfg(feature = "m11-track")]
    crate::workers::save(metrics);
    result
}
