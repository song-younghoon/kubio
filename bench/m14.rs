// Only in the disposable M14 sources. One listener set per runtime,
// one named origin, one site. No process-global merging by address alone.
use serde_json::{Value, json};
use std::sync::{Arc, Mutex, OnceLock};
use tokio::{
    runtime::{Handle, Id, Runtime},
    sync::Semaphore,
};

type Member = Option<(String, Arc<Semaphore>)>;
struct Trial {
    arm: String,
    ids: Vec<Id>,
    members: Mutex<Vec<Member>>,
}
static TRIAL: OnceLock<Trial> = OnceLock::new();

pub fn install(arm: &str, rt: &[Runtime]) {
    let ids = rt.iter().map(|r| r.handle().id()).collect();
    assert!(
        TRIAL
            .set(Trial {
                arm: arm.into(),
                ids,
                members: Mutex::new(vec![None; rt.len()])
            })
            .is_ok()
    );
}

fn trial() -> &'static Trial {
    TRIAL.get().expect("M14 launcher")
}
pub fn owner() -> usize {
    let id = Handle::current().id();
    trial()
        .ids
        .iter()
        .position(|v| *v == id)
        .expect("unknown runtime")
}

pub fn register(origin: String, slots: &mut Arc<Semaphore>) -> Result<(), String> {
    let t = trial();
    let local = if t.arm == "L" { 64 } else { 128 };
    if slots.available_permits() != local || !origin.starts_with("http://127.0.0.1:") {
        return Err("unexpected admission or origin".into());
    }
    let mut members = t.members.lock().unwrap();
    let i = owner();
    if members[i].is_some() {
        return Err("no second registration or reload".into());
    }
    if let Some((key, first)) = members.iter().flatten().next() {
        if origin != *key {
            return Err("different origin".into());
        }
        if t.arm == "G" {
            *slots = first.clone();
        }
    }
    members[i] = Some((origin, slots.clone()));
    Ok(())
}

pub fn binding() -> Value {
    let t = trial();
    let all = t.members.lock().unwrap();
    let entries: Vec<_> = all
        .iter()
        .map(|m| m.as_ref().expect("incomplete set"))
        .collect();
    let shared = entries.len() == 2 && Arc::ptr_eq(&entries[0].1, &entries[1].1);
    assert_eq!(shared, t.arm == "G");
    let free: Vec<_> = entries.iter().map(|m| m.1.available_permits()).collect();
    let ids: Vec<_> = t.ids.iter().map(ToString::to_string).collect();
    json!({"arm":t.arm,"origin":entries[0].0,"shared":shared,"free_views":free,
        "unique_free":if shared {free[0]}else{free.iter().sum::<usize>()},"runtimes":ids})
}

#[cfg(feature = "m12-track")]
pub mod trace {
    use super::*;
    use std::{collections::BTreeMap, sync::LazyLock, time::Instant};
    use tokio::sync::OwnedSemaphorePermit;

    const CAP: usize = 256;
    static EPOCH: LazyLock<Instant> = LazyLock::new(Instant::now);
    static TRACE: LazyLock<Mutex<Trace>> = LazyLock::new(|| Mutex::new(Trace::new()));

    struct Trace {
        held: [usize; 2],
        peak: usize,
        peaks: [usize; 2],
        acquired: [u64; 2],
        released: [u64; 2],
        attempts: [u64; 2],
        mapped: [u64; 2],
        codes: BTreeMap<u16, u64>,
        reasons: BTreeMap<&'static str, u64>,
        local_denied: [u64; 2],
        spare_on_denial: [u64; 2],
        events: Vec<Value>,
        lost: u64,
    }
    impl Trace {
        fn new() -> Self {
            Self {
                held: [0; 2],
                peak: 0,
                peaks: [0; 2],
                acquired: [0; 2],
                released: [0; 2],
                attempts: [0; 2],
                mapped: [0; 2],
                codes: BTreeMap::new(),
                reasons: [
                    "local_full",
                    "global_full",
                    "no_healthy",
                    "origin_503",
                    "header_timeout",
                    "transport_502",
                    "inbound",
                    "other",
                ]
                .into_iter()
                .map(|k| (k, 0))
                .collect(),
                local_denied: [0; 2],
                spare_on_denial: [0; 2],
                events: Vec::with_capacity(CAP),
                lost: 0,
            }
        }
        fn failure(&mut self, i: usize, reason: &'static str) {
            *self.reasons.get_mut(reason).unwrap() += 1;
            if reason == "local_full" {
                self.local_denied[i] += 1;
                self.spare_on_denial[i] += u64::from(self.held[1 - i] < 64);
            }
            if self.events.len() == CAP {
                self.lost += 1;
                return;
            }
            let t = trial();
            let members = t.members.lock().unwrap();
            let (origin, _) = members[i].as_ref().unwrap();
            self.events.push(json!({"ns":EPOCH.elapsed().as_nanos(),"listener":i,"runtime":t.ids[i].to_string(),
                "origin":origin,"branch":reason,"held":self.held,"total":self.held.iter().sum::<usize>(),
                "waiters":0,"released":self.released,"peak":self.peak}));
        }
    }

    // Serialize the actual try/drop AND the counter mutation in this build.
    // Never infer pressure from a later read of available_permits().
    pub fn acquire(slots: &Arc<Semaphore>) -> Option<OwnedSemaphorePermit> {
        let i = owner();
        let mut s = TRACE.lock().unwrap();
        let Ok(p) = slots.clone().try_acquire_owned() else {
            s.failure(
                i,
                if trial().arm == "L" {
                    "local_full"
                } else {
                    "global_full"
                },
            );
            return None;
        };
        s.held[i] += 1;
        s.peaks[i] = s.peaks[i].max(s.held[i]);
        s.peak = s.peak.max(s.held.iter().sum());
        s.acquired[i] += 1;
        Some(p)
    }
    pub fn release(i: usize, p: OwnedSemaphorePermit) {
        let mut s = TRACE.lock().unwrap();
        drop(p);
        s.held[i] -= 1;
        s.released[i] += 1;
    }
    pub fn attempt() {
        TRACE.lock().unwrap().attempts[owner()] += 1;
    }
    pub fn mapped() {
        TRACE.lock().unwrap().mapped[owner()] += 1;
    }
    pub fn fail(reason: &'static str) {
        TRACE.lock().unwrap().failure(owner(), reason);
    }
    pub fn response(code: u16) {
        let mut s = TRACE.lock().unwrap();
        *s.codes.entry(code).or_default() += 1;
        if code == 503 {
            s.failure(owner(), "origin_503");
        }
    }
    pub fn snapshot(reset: bool) -> Value {
        let mut s = TRACE.lock().unwrap();
        let data = json!({"held":s.held,"peak":s.peak,"peaks":s.peaks,"acquired":s.acquired.iter().sum::<u64>(),
            "released":s.released.iter().sum::<u64>(),"by_owner":s.acquired,"returns":s.released,"waiters":0,
            "attempts":s.attempts,"admission_503":s.mapped,"origin_codes":s.codes,"reasons":s.reasons,
            "local_denied":s.local_denied,"spare_on_denial":s.spare_on_denial,"events":s.events,
            "lost":s.lost,"cap":CAP,"binding":binding()});
        if reset {
            assert_eq!(s.held, [0, 0]);
            *s = Trace::new();
        }
        data
    }
}
