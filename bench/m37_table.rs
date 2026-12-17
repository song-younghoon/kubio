// Standalone diagnostic. The runner copies the exact N table into a temporary
// module and appends a test-only entry point inside it for virtual time.
use std::net::Ipv4Addr;
use std::time::Instant;

#[derive(Debug, PartialEq)]
enum Reject {
    Limited(u32),
    Saturated,
}

mod bucket;

fn pss() -> [u64; 2] {
    let snapshot = std::fs::read_to_string("/proc/self/smaps_rollup").unwrap();
    ["Pss:", "Pss_Anon:"].map(|k| {
        snapshot
            .lines()
            .find_map(|line| line.strip_prefix(k))
            .unwrap()
            .split_ascii_whitespace()
            .next()
            .unwrap()
            .parse()
            .unwrap()
    })
}

fn main() {
    let mut tables = Vec::new();
    let before = pss();
    let mut rows = Vec::new();
    // A saturated miss must never scan the table. After a full refill
    // every address below is fresh and replaces exactly one prior key.
    for _ in 0..4 {
        let limit = bucket::Limit::new(
            toml::from_str("requests=1\nperiod_ms=1000\nburst=1\nmax_clients=65536").unwrap(),
        );
        let count = limit.spec.validate().unwrap() as u32;
        let mut times = Vec::new();
        for (base, ns) in [(1, 0), (count + 1, 0), (count + 1, 1_000_000_000)] {
            let started = Instant::now();
            for i in base..base + count {
                let got = limit.virtual_take(Ipv4Addr::from(i).into(), ns);
                if base > 1 && ns == 0 {
                    assert_eq!(got, Err(Reject::Saturated))
                } else {
                    got.unwrap();
                }
            }
            times.push(started.elapsed().as_nanos() as u64);
        }
        rows.push(serde_json::json!({
            "counts": limit.snapshot("virtual"),
            "ns": times,
            "pss_kib": pss(),
        }));
        tables.push(limit);
    }
    let data = serde_json::json!({"before_kib":before,"rows":rows});
    println!("{data}");
    std::hint::black_box(tables);
}
