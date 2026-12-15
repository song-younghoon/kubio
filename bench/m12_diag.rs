// Temporary M12 instrumented build only. No ownership decisions depend on
// worker indices. All IDs (including Tokio runtime IDs) are scoped to a PID.
use hyper_util::client::legacy::connect::HttpInfo;
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    fs,
    sync::{
        Arc, Mutex, OnceLock, Weak,
        atomic::{AtomicU64, Ordering::Relaxed},
    },
    thread,
};
use tokio::runtime::{Handle, Id};

static STATES: Mutex<Vec<Weak<crate::server::State>>> = Mutex::new(Vec::new());
static POOLS: Mutex<Vec<Arc<Pool>>> = Mutex::new(Vec::new());
static SOCKETS: Mutex<Vec<Arc<Socket>>> = Mutex::new(Vec::new());

// Bound to one actual normal hyper Client at build(), also retained by
// Connector clones. Count even speculative dials, distinct from HttpInfo below.
pub struct Pool {
    id: usize,
    runtime: Id,
    attempts: AtomicU64,
    cross_runtime: AtomicU64,
    dial_ports: Mutex<Vec<u16>>,
}

impl Pool {
    pub fn new() -> Arc<Self> {
        let mut pools = POOLS.lock().unwrap();
        let pool = Arc::new(Self {
            id: pools.len() + 1,
            runtime: Handle::current().id(),
            attempts: AtomicU64::new(0),
            cross_runtime: AtomicU64::new(0),
            dial_ports: Mutex::default(),
        });
        pools.push(pool.clone());
        pool
    }

    fn check_runtime(&self) {
        if self.runtime != Handle::current().id() {
            self.cross_runtime.fetch_add(1, Relaxed);
        }
    }

    pub fn dialing(&self) {
        self.check_runtime();
        self.attempts.fetch_add(1, Relaxed);
    }

    pub fn connected(&self, port: u16) {
        self.check_runtime();
        self.dial_ports.lock().unwrap().push(port);
    }

    pub fn request(&self) {
        self.check_runtime();
        // Background tasks such as health checks have no downstream socket.
        let _ = CURRENT.try_with(|socket| {
            socket.check_runtime();
            if *socket.pool.get_or_init(|| self.id) != self.id {
                socket.pool_mismatch.fetch_add(1, Relaxed);
            }
            socket.upstream_requests.fetch_add(1, Relaxed);
        });
    }

    pub fn response(&self, extensions: &http::Extensions) {
        self.check_runtime();
        let _ = CURRENT.try_with(|socket| {
            socket.check_runtime();
            // The M12 single loopback origin has a fixed destination. The
            // source port identifies a live upstream TCP connection.
            if let Some(info) = extensions.get::<HttpInfo>() {
                let port = info.local_addr().port();
                let mut ports = socket.upstream_ports.lock().unwrap();
                *ports.entry(port).or_default() += 1;
            }
        });
    }
}

// Tokio task-local scope follows the request across yields, including
// concurrent h2 streams. It is never used by the connector to choose a pool.
tokio::task_local!(static CURRENT: Arc<Socket>);

#[derive(Clone, Copy)]
pub struct Listener {
    port: u16,
    state: usize,
    runtime: Id,
    workers: usize,
}

impl Listener {
    pub fn new(port: u16, state: &Arc<crate::server::State>) -> Self {
        let mut states = STATES.lock().unwrap();
        let key = Arc::downgrade(state);
        let state = states
            .iter()
            .position(|s| s.ptr_eq(&key))
            .unwrap_or_else(|| {
                states.push(key);
                states.len() - 1
            });
        let handle = Handle::current();
        Self {
            port,
            state: state + 1,
            runtime: handle.id(),
            workers: handle.metrics().num_workers(),
        }
    }

    pub fn socket(self, client_port: u16, tls: bool, h2: bool) -> Arc<Socket> {
        let socket = Arc::new(Socket {
            listener: self,
            client_port,
            tls,
            h2,
            pool: OnceLock::new(),
            pool_mismatch: AtomicU64::new(0),
            cross_runtime: AtomicU64::new(0),
            probes: AtomicU64::new(0),
            upstream_requests: AtomicU64::new(0),
            upstream_ports: Mutex::default(),
            entered: Default::default(),
            transitions: Default::default(),
        });
        socket.check_runtime();
        SOCKETS.lock().unwrap().push(socket.clone());
        socket
    }
}

// M12 only uses multi-thread runtimes with one or two execution workers.
thread_local! {
    static WORKER: usize = {
        let tid = thread::current().id();
        let metrics = Handle::current().metrics();
        (0..metrics.num_workers())
            .find(|&i| metrics.worker_thread_id(i) == Some(tid))
            .expect("request outside Tokio worker")
    };
}

pub struct Socket {
    listener: Listener,
    client_port: u16,
    tls: bool,
    h2: bool,
    pool: OnceLock<usize>,
    pool_mismatch: AtomicU64,
    cross_runtime: AtomicU64,
    probes: AtomicU64,
    upstream_requests: AtomicU64,
    upstream_ports: Mutex<BTreeMap<u16, u64>>,
    entered: [AtomicU64; 2],
    transitions: [[AtomicU64; 2]; 2],
}

impl Socket {
    fn check_runtime(&self) {
        if self.listener.runtime != Handle::current().id() {
            self.cross_runtime.fetch_add(1, Relaxed);
        }
    }

    pub async fn observe<F: Future>(self: Arc<Self>, load: bool, process: F) -> F::Output {
        if !load {
            self.probes.fetch_add(1, Relaxed);
            return process.await;
        }
        self.check_runtime();
        let from = WORKER.with(|&i| i);
        self.entered[from].fetch_add(1, Relaxed);
        let response = CURRENT.scope(self.clone(), process).await;
        self.check_runtime();
        self.transitions[from][WORKER.with(|&i| i)].fetch_add(1, Relaxed);
        response
    }

    fn report(&self, id: usize) -> Value {
        let n = self.listener.workers;
        let read = |v: &[AtomicU64; 2]| v[..n].iter().map(|x| x.load(Relaxed)).collect::<Vec<_>>();
        let threads = read(&self.entered);
        let transitions: Vec<_> = self.transitions[..n].iter().map(read).collect();
        let returned: Vec<u64> = (0..n)
            .map(|i| transitions.iter().map(|row| row[i]).sum())
            .collect();
        json!({
            "connection": id, "client_port": self.client_port,
            "listener": self.listener.port, "state": self.listener.state,
            "runtime": self.listener.runtime.to_string(), "pool": self.pool.get().copied().unwrap_or(0),
            "tls": self.tls, "h2": self.h2, "probes": self.probes.load(Relaxed),
            "count": threads.iter().sum::<u64>(), "threads": threads,
            "returned": returned, "transitions": transitions,
            "cross_runtime": self.cross_runtime.load(Relaxed),
            "pool_mismatch": self.pool_mismatch.load(Relaxed),
            "upstream_requests": self.upstream_requests.load(Relaxed),
            "upstream_ports": *self.upstream_ports.lock().unwrap()
        })
    }
}

pub fn save() {
    let sockets: Vec<_> = SOCKETS
        .lock()
        .unwrap()
        .iter()
        .enumerate()
        .map(|(i, s)| s.report(i))
        .collect();
    let pools: Vec<_> = POOLS
        .lock()
        .unwrap()
        .iter()
        .map(|p| {
            let ports = p.dial_ports.lock().unwrap();
            json!({
                "id": p.id, "runtime": p.runtime.to_string(),
                "attempts": p.attempts.load(Relaxed), "dials": ports.len(), "dial_ports": *ports,
                "cross_runtime": p.cross_runtime.load(Relaxed)
            })
        })
        .collect();
    let out = json!({"pid":std::process::id(),"sockets":sockets,"pools":pools});
    serde_json::to_writer(fs::File::create_new("diag.json").unwrap(), &out).unwrap();
}
