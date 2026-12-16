//! Owner-only client. Scan the global sequence before any name filtering.
//! The server sees no host, cursor or on-disk configuration from the client.
use crate::{
    config,
    tls::{
        history::{CAPACITY, Event, Snapshot, Trigger},
        risk::Risk,
    },
};
use serde::Serialize;
use std::{
    collections::HashMap,
    fmt::Write,
    path::{Path, PathBuf},
};

pub const USAGE: &str = "kubio cert events -c site.toml [--host NAME] [--limit 1..256] [--after RUN:SEQ] [--json]
Without a cursor: latest matching events (default 20), next_cursor tracks from now.
With --after: ascending, exclusive. Keep the same host filter. Save next_cursor only after processing.
Exit 0 initial/continuous, 4 overwritten or new run (inspect gap before resuming),
3 incomplete or unavailable control reply, 64 invalid arguments or future cursor.";
const INVALID: &str =
    "certificate history unavailable or incomplete (requires M34); keep the previous cursor";
pub struct Options {
    host: Option<String>,
    limit: usize,
    after: Option<(String, u64)>,
    json: bool,
}

fn valid_id(id: &str) -> bool {
    id.len() == 32
        && id
            .bytes()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
}
fn name(host: &str) -> bool {
    config::domain(host.strip_prefix("*.").unwrap_or(host))
        && host.bytes().all(|c| !c.is_ascii_uppercase())
}
fn number(s: &str) -> Option<u64> {
    s.bytes()
        .all(|c| c.is_ascii_digit())
        .then(|| s.parse().ok())?
}
pub fn parse(args: &[String]) -> Option<(PathBuf, Options)> {
    let (mut file, mut limit, mut host, mut after, mut json) = (None, None, None, None, false);
    let mut it = args.iter();
    while let Some(k) = it.next() {
        match k.as_str() {
            "-c" if file.is_none() => {
                let p = it.next()?;
                if p.starts_with('-') || p.is_empty() {
                    return None;
                }
                file = Some(PathBuf::from(p))
            }
            "--limit" if limit.is_none() => {
                let n = usize::try_from(number(it.next()?)?).ok()?;
                if !(1..=CAPACITY).contains(&n) {
                    return None;
                }
                limit = Some(n)
            }
            "--host" if host.is_none() => {
                let n = it.next()?;
                let n = n.strip_suffix('.').unwrap_or(n).to_ascii_lowercase();
                if !name(&n) {
                    return None;
                }
                host = Some(n)
            }
            "--after" if after.is_none() => {
                let (id, n) = it.next()?.split_once(':')?;
                if !valid_id(id) {
                    return None;
                }
                after = Some((id.to_owned(), number(n)?))
            }
            "--json" if !json => json = true,
            _ => return None,
        }
    }
    Some((
        file?,
        Options {
            host,
            limit: limit.unwrap_or(20),
            after,
            json,
        },
    ))
}

fn reasons_ok(list: &[Box<str>]) -> bool {
    list.len() <= 4
        && list.iter().all(|code| {
            matches!(
                code.as_ref(),
                "missing_leaf"
                    | "issuance_overdue"
                    | "first_issue"
                    | "issuance_failed"
                    | "expired"
                    | "not_yet_valid"
                    | "imminent"
                    | "expiring"
                    | "renewal_delayed"
                    | "replacement_failed"
                    | "renewal_failed"
                    | "retry_overdue"
                    | "retry_at_or_after_expiry"
            )
        })
}

fn valid_row(e: &Event) -> bool {
    if !name(&e.host)
        || e.generation == 0
        || e.identity == 0
        || e.identity >= 1 << 53
        || !matches!(e.source.as_ref(), "manual" | "local" | "acme")
        || e.previous == Some(e.risk)
        || matches!(e.previous, Some(Risk::Unmonitored | Risk::Off))
        || !reasons_ok(&e.risk_reasons)
        || !reasons_ok(&e.previous_reasons)
        || e.failure_stage.as_deref().is_some_and(|s| {
            !matches!(
                s,
                "manual"
                    | "account"
                    | "storage"
                    | "authorization"
                    | "order"
                    | "candidate"
                    | "local"
                    | "finalization"
            )
        })
    {
        return false;
    }
    if e.risk == Risk::Unmonitored {
        return matches!(e.trigger, Trigger::Removed | Trigger::TlsOff)
            && e.previous.is_some()
            && e.ended_in_generation.is_some_and(|g| g > e.generation)
            && e.available.is_none()
            && e.not_after.is_none()
            && e.remaining_seconds.is_none()
            && e.retry_margin_seconds.is_none()
            && e.risk_reasons.is_empty();
    }
    let now = e.at_ms.div_euclid(1000);
    !matches!(e.trigger, Trigger::Removed | Trigger::TlsOff)
        && (e.risk.alarm() || e.previous.is_some_and(Risk::alarm))
        && e.ended_in_generation.is_none()
        && e.remaining_seconds == e.not_after.map(|end| end.saturating_sub(now).max(0))
        && (e.not_after.is_some() || e.retry_margin_seconds.is_none())
        && match e.risk {
            Risk::Off | Risk::Unmonitored => false,
            Risk::Unavailable => e.available == Some(false) && !e.risk_reasons.is_empty(),
            Risk::Preparing => e.available == Some(false) && e.not_after.is_none(),
            Risk::Warning if e.not_after.is_none() => {
                e.available == Some(false) && !e.risk_reasons.is_empty()
            }
            _ => {
                e.available == Some(true)
                    && e.not_after.is_some_and(|end| end > now)
                    && (e.risk == Risk::Normal) == e.risk_reasons.is_empty()
            }
        }
}

fn decode(text: &str) -> Option<Snapshot<Event>> {
    let s: Snapshot<Event> = serde_json::from_str(text.strip_suffix('\n')?).ok()?;
    if s.version != 1
        || s.capacity != CAPACITY
        || !valid_id(&s.run_id)
        || s.events.len() as u64 != s.latest.min(CAPACITY as u64)
        || s.overwritten != s.latest.saturating_sub(CAPACITY as u64)
        || s.oldest != (s.latest != 0).then_some(s.overwritten + 1)
        || s.events.iter().enumerate().any(|(i, e)| {
            e.seq != s.overwritten + 1 + i as u64 || e.run_id != s.run_id || !valid_row(e)
        })
        || s.events
            .windows(2)
            .any(|w| w[1].elapsed_ms < w[0].elapsed_ms)
    {
        return None;
    }
    Some(s)
}

#[derive(Serialize)]
struct Row<'a> {
    #[serde(flatten)]
    event: &'a Event,
    previous_duration_ms: Option<u64>,
}

#[derive(Serialize)]
struct Page<'a> {
    version: u8,
    run_id: &'a str,
    capacity: usize,
    oldest: Option<u64>,
    latest: u64,
    overwritten: u64,
    gap: &'static str,
    missing: Option<u64>,
    older_available: bool,
    has_more: bool,
    next_cursor: String,
    events: Vec<Row<'a>>,
}

fn page<'a>(s: &'a Snapshot<Event>, opts: &Options) -> Option<Page<'a>> {
    let (gap, missing, after) = match &opts.after {
        None => ("initial", None, 0),
        Some((run, _)) if **run != *s.run_id => ("restart", None, 0),
        Some((_, n)) if *n > s.latest => return None,
        Some((_, n)) if *n < s.overwritten => ("overwritten", Some(s.overwritten - n), *n),
        Some((_, n)) => ("none", Some(0), *n),
    };
    let mut matches = Vec::new();
    let mut last = HashMap::new();
    for e in &s.events {
        // Normal and preparing can alternate without a risk event. Only
        // close an alarm when its opening edge is still in this snapshot.
        let previous_duration_ms = last
            .insert((&e.host, e.identity), (e.risk, e.elapsed_ms))
            .filter(|(risk, _)| {
                risk.alarm() && Some(*risk) == e.previous && e.risk != Risk::Unmonitored
            })
            .map(|(_, start)| e.elapsed_ms - start);
        if e.seq > after && opts.host.as_deref().is_none_or(|h| h == &*e.host) {
            matches.push(Row {
                event: e,
                previous_duration_ms,
            })
        }
    }
    // A first read is a tail view, never a claim of continuous coverage.
    // A follow-up advances over nonmatches up to, but not through, the
    // first matching event omitted from this page.
    let older_available = opts.after.is_none() && matches.len() > opts.limit;
    if older_available {
        matches.drain(..matches.len() - opts.limit);
    }
    let has_more = matches.len() > opts.limit;
    let through = matches
        .get(opts.limit)
        .map_or(s.latest, |r| r.event.seq - 1);
    matches.truncate(opts.limit);
    Some(Page {
        version: s.version,
        run_id: &s.run_id,
        capacity: s.capacity,
        oldest: s.oldest,
        latest: s.latest,
        overwritten: s.overwritten,
        gap,
        missing,
        older_available,
        has_more,
        next_cursor: format!("{}:{through}", s.run_id),
        events: matches,
    })
}

fn label<T: Serialize>(value: T) -> String {
    serde_json::to_value(value)
        .unwrap()
        .as_str()
        .unwrap_or("-")
        .to_string()
}

fn human(p: &Page) -> String {
    let mut out = format!(
        "run={} retained={}..{} capacity={} overwritten={} gap={} missing={}\n",
        p.run_id,
        p.oldest.unwrap_or(0),
        p.latest,
        p.capacity,
        p.overwritten,
        p.gap,
        p.missing
            .map_or_else(|| "unknown".to_owned(), |n| n.to_string())
    );
    match p.gap {
        "restart" => out.push_str(
            "Run changed. Prior loss unknown. Save the new cursor only after reviewing this gap.\n",
        ),
        "overwritten" => {
            out.push_str("Global records lost. Cannot attribute missing events to this host.\n")
        }
        "initial" if p.overwritten > 0 => {
            out.push_str("Earlier events have expired from global history.\n")
        }
        _ => {}
    }
    if p.events.is_empty() {
        out.push_str(if p.latest == 0 {
            "Empty history.\n"
        } else {
            "No matching records in this range.\n"
        })
    }
    if p.older_available {
        out.push_str("Older matching events retained. Use --limit 256.\n")
    }
    for row in &p.events {
        let e = row.event;
        let date = time::OffsetDateTime::from_unix_timestamp_nanos(i128::from(e.at_ms) * 1_000_000)
            .map(|dt| {
                format!(
                    "{}T{:02}:{:02}:{:02}.{:03}Z",
                    dt.date(),
                    dt.hour(),
                    dt.minute(),
                    dt.second(),
                    dt.millisecond()
                )
            })
            .unwrap_or_else(|_| format!("utc_ms={}", e.at_ms));
        let _ = write!(
            out,
            "#{} {} {} gen={} site={} id={} {} v{} {} -> {} via {}",
            e.seq,
            date,
            e.host,
            e.generation,
            e.site,
            e.identity,
            e.source,
            e.version,
            label(e.previous),
            label(e.risk),
            label(e.trigger)
        );
        if let Some(g) = e.ended_in_generation {
            let _ = write!(out, " ended_in_gen={g}");
        }
        if let Some(available) = e.available {
            let _ = write!(out, " available={available}");
        }
        if !e.previous_reasons.is_empty() {
            let _ = write!(out, " prior={}", e.previous_reasons.join(","));
        }
        if !e.risk_reasons.is_empty() {
            let _ = write!(out, " why={}", e.risk_reasons.join(","));
        }
        if let Some(stage) = &e.failure_stage {
            let _ = write!(out, " stage={stage}");
        }
        if let Some(ms) = row.previous_duration_ms {
            let _ = write!(out, " previous_ms={ms}");
        }
        out.push('\n');
    }
    let _ = writeln!(out, "next_cursor={} has_more={}", p.next_cursor, p.has_more);
    out
}

pub async fn run(file: &Path, opts: Options) -> Result<u8, String> {
    let text = crate::server::request(file, "cert events")
        .await
        .map_err(|_| INVALID)?;
    let snap = decode(&text).ok_or(INVALID)?;
    let Some(p) = page(&snap, &opts) else {
        eprintln!("future cursor for this run; check the instance or omit --after to start again");
        return Ok(64);
    };
    let data = if opts.json {
        serde_json::to_string(&p).unwrap() + "\n"
    } else {
        human(&p)
    };
    std::io::Write::write_all(&mut std::io::stdout().lock(), data.as_bytes())
        .map_err(|_| "could not write history; retain the previous cursor")?;
    Ok(if matches!(p.gap, "restart" | "overwritten") {
        4
    } else {
        0
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    const ID: &str = "1234567890abcdef1234567890abcdef";
    fn sample() -> Snapshot<Event> {
        let events = (101..=356).map(|seq|json!({
            "run_id":ID,"seq":seq,"elapsed_ms":seq,"at_ms":-1,"site":0,
            "generation":4,"identity":1,"version":2,"source":"manual","failure_stage":null,
            "host":if seq%3==0{"a.test"}else{"b.test"},
            "trigger":"clock","previous":"normal","risk":"critical","risk_reasons":["imminent"],
            "previous_reasons":[],"available":true,"ended_in_generation":null,
            "not_after":10,"remaining_seconds":11,"retry_margin_seconds":null
        })).collect::<Vec<_>>();
        let raw = json!({"version":1,"run_id":ID,"oldest":101,"latest":356,"overwritten":100,"capacity":256,"events":events});
        decode(&(raw.to_string() + "\n")).unwrap()
    }
    fn options(tail: &str) -> Options {
        parse(
            &format!("-c x {tail}")
                .split_whitespace()
                .map(String::from)
                .collect::<Vec<_>>(),
        )
        .unwrap()
        .1
    }
    #[test]
    fn gaps_are_global_and_filters_do_not_stall_or_skip() {
        let s = sample();
        for (after, lost) in [(98, 2), (99, 1), (100, 0), (101, 0)] {
            let o = options(&format!("--after {ID}:{after} --host absent.test"));
            let p = page(&s, &o).unwrap();
            assert_eq!(p.missing, Some(lost));
            assert!(p.events.is_empty() && !p.has_more);
            assert_eq!(p.next_cursor, format!("{ID}:356"));
        }
        let mut cursor = format!("{ID}:100");
        let mut seen = Vec::new();
        loop {
            let p = page(
                &s,
                &options(&format!("--host A.Test. --after {cursor} --limit 2")),
            )
            .unwrap();
            seen.extend(p.events.iter().map(|r| r.event.seq));
            assert_ne!(cursor, p.next_cursor);
            cursor = p.next_cursor;
            if !p.has_more {
                break;
            }
        }
        assert_eq!(seen, (102..=356).step_by(3).collect::<Vec<_>>());
        assert_eq!(cursor, format!("{ID}:356"));
        assert!(page(&s, &options(&format!("--after {ID}:357"))).is_none());
        let p = page(&s, &options("--after 01234567890123456789012345678901:357")).unwrap();
        assert_eq!(
            (p.gap, p.missing, p.events.len(), p.has_more),
            ("restart", None, 20, true)
        );
    }
    #[test]
    fn reject_short_mixed_and_impossible_snapshots() {
        let s = sample();
        let text = serde_json::to_string(&s).unwrap();
        assert!(decode(&text).is_none());
        let mut raw = serde_json::to_value(&s).unwrap();
        for (field, v) in [
            ("seq", json!(300)),
            ("elapsed_ms", json!(0)),
            ("run_id", json!("other")),
            ("risk", json!("normal")),
            ("risk_reasons", json!(["unexpected"])),
            ("host", json!("x\ny")),
            ("generation", json!(0)),
        ] {
            raw["events"][2][field] = v;
            assert!(decode(&(raw.to_string() + "\n")).is_none());
            raw["events"][2] = serde_json::to_value(&s.events[2]).unwrap();
        }
        raw["events"].as_array_mut().unwrap().pop();
        assert!(decode(&(raw.to_string() + "\n")).is_none());
    }
}
