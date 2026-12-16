//! Read-only client. The server owns the thresholds, clock and risk decision.
use serde::{Deserialize, Serialize};
use std::{
    fmt::Write,
    path::{Path, PathBuf},
};

const INVALID: &str = "certificate status unavailable or incomplete (requires M33)";
pub const USAGE: &str = "kubio cert status -c site.toml [--json] [--only-problems] [--check]";

#[derive(Default)]
pub struct Options {
    json: bool,
    problems: bool,
    check: bool,
}

pub fn parse(args: &[String]) -> Option<(PathBuf, Options)> {
    let mut opts = Options::default();
    let mut file = None;
    let mut tokens = args.iter();
    while let Some(token) = tokens.next() {
        match token.as_str() {
            "-c" if file.is_none() => {
                let value = tokens.next()?;
                if value.is_empty() || value.starts_with('-') {
                    return None;
                }
                file = Some(PathBuf::from(value))
            }
            "--json" if !opts.json => opts.json = true,
            "--only-problems" if !opts.problems => opts.problems = true,
            "--check" if !opts.check => opts.check = true,
            _ => return None,
        }
    }
    Some((file?, opts))
}

#[derive(Serialize, Deserialize, Eq, PartialEq, Copy, Clone, PartialOrd, Ord)]
#[serde(rename_all = "snake_case")]
enum Grade {
    Unavailable,
    Critical,
    Warning,
    Preparing,
    Normal,
    Off,
}

#[derive(Serialize, Deserialize)]
struct Row {
    site: usize,
    host: String,
    source: String,
    state: String,
    available: bool,
    risk: Grade,
    risk_reasons: Vec<String>,
    action: String,
    observed_at: i64,
    #[serde(deserialize_with = "Option::deserialize")]
    not_before: Option<i64>,
    #[serde(deserialize_with = "Option::deserialize")]
    not_after: Option<i64>,
    #[serde(deserialize_with = "Option::deserialize")]
    remaining_seconds: Option<i64>,
    #[serde(deserialize_with = "Option::deserialize")]
    retry_at: Option<i64>,
    #[serde(deserialize_with = "Option::deserialize")]
    retry_margin_seconds: Option<i64>,
    #[serde(flatten)]
    details: serde_json::Map<String, serde_json::Value>,
}

#[derive(Deserialize)]
struct Reply {
    generation: u64,
    live: u8,
    ready: u8,
    draining: u8,
    certificates: Vec<Row>,
}

fn advice(action: &str) -> &'static str {
    match action {
        "replace_pair" => {
            "prepare the chain and key, validate with kubio check, then use kubio cert reload"
        }
        "check_storage" => {
            "check free space and owner permissions on .kubio/tls (0700 directories and 0600 files)"
        }
        "check_challenge" => "check validation reachability, DNS and listener ports",
        "check_issuer" => "check issuer status, chain, names and validity",
        "check_local_ca" => "check local root validity and storage",
        "check_validity" => "check UTC and the certificate validity range",
        "wait_for_issuance" => "wait for issuance and check status again",
        "none" => "no action",
        _ => "check CA availability and account access before the next retry",
    }
}

fn summary(text: &str, opts: Options) -> Result<(u8, String), String> {
    let reply: Reply = serde_json::from_str(text).map_err(|_| INVALID)?;
    let mut rows = reply.certificates;
    let total = rows.len();
    if reply.live != 1
        || reply.ready != 1
        || reply.draining != 0
        || reply.generation == 0
        || total == 0
        || rows.iter().enumerate().any(|(i, r)| {
            i != r.site
                || r.observed_at != rows[0].observed_at
                || r.host.is_empty()
                || (r.source == "off") != (r.risk == Grade::Off)
                || !matches!(r.source.as_str(), "off" | "acme" | "local" | "manual")
                || r.not_before.is_some() != r.not_after.is_some()
                || r.available
                    != r.not_before
                        .zip(r.not_after)
                        .is_some_and(|(start, end)| (start..end).contains(&r.observed_at))
                || match r.risk {
                    Grade::Normal | Grade::Critical => !r.available,
                    Grade::Warning => !r.available && r.not_after.is_some(),
                    Grade::Unavailable => r.available,
                    Grade::Preparing | Grade::Off => r.not_after.is_some(),
                }
                || r.retry_margin_seconds
                    != r.not_after
                        .zip(r.retry_at)
                        .map(|(end, t)| end.saturating_sub(t))
        })
    {
        return Err(INVALID.into());
    }
    rows.sort_unstable_by(|a, b| {
        (a.risk, a.not_after, &a.host).cmp(&(b.risk, b.not_after, &b.host))
    });
    let monitored = rows.iter().filter(|r| r.risk != Grade::Off).count();
    let problems = rows.iter().take_while(|r| r.risk < Grade::Normal).count();
    let exit = match rows[0].risk {
        Grade::Unavailable | Grade::Critical => 2,
        Grade::Preparing | Grade::Warning => 1,
        _ => 0,
    };
    let first = (problems > 0).then(|| rows[0].site);
    if opts.problems {
        rows.truncate(problems);
    }
    let mut out = if opts.json {
        serde_json::json!({"generation":reply.generation,"total":total,"monitored":monitored,"problems":problems,"first_site":first,"certificates":rows}).to_string()
    } else {
        let mut buf = format!(
            "generation={} total={total} monitored={monitored} problems={problems}",
            reply.generation
        );
        let show = |v: Option<i64>| v.map_or_else(|| "-".to_owned(), |n| n.to_string());
        for row in rows {
            let grade = serde_json::to_value(row.risk).unwrap();
            let _ = write!(
                buf,
                "\n[{}] {} {} {} {} available={} expires_utc={} remaining_s={} retry_at={} retry_margin_s={} {}",
                row.site,
                row.host,
                grade.as_str().unwrap(),
                row.source,
                row.state,
                row.available,
                show(row.not_after),
                show(row.remaining_seconds),
                show(row.retry_at),
                show(row.retry_margin_seconds),
                row.risk_reasons.join(",")
            );
            if row.risk < Grade::Normal {
                let _ = write!(buf, "\n  {}", advice(&row.action));
            }
        }
        if let Some(site) = first {
            let _ = write!(
                buf,
                "\nFirst site [{site}]. Verify with kubio cert status -c <config> --json --check"
            );
        }
        buf
    };
    out.push('\n');
    Ok((if opts.check { exit } else { 0 }, out))
}

pub async fn run(file: &Path, opts: Options) -> Result<u8, String> {
    let text = crate::server::request(file, "status").await?;
    let (exit, out) = summary(&text, opts)?;
    print!("{out}");
    Ok(exit)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn no_leaf_can_be_a_first_issue_warning() {
        let s = serde_json::json!({"live":1,"ready":1,"draining":0,"generation":2,
            "certificates":[{"host":"first.test","site":0,"source":"acme","state":"retry","available":false,
            "risk":"warning","risk_reasons":["first_issue","issuance_failed"],"action":"check_acme","observed_at":22,
            "not_after":null,"not_before":null,"remaining_seconds":null,"retry_at":27,"retry_margin_seconds":null}]});
        let opts = Options {
            check: true,
            ..Default::default()
        };
        assert_eq!(summary(&s.to_string(), opts).unwrap().0, 1);
    }

    #[test]
    fn malformed_or_missing_fields_cannot_report_healthy() {
        for s in [
            "",
            "{}",
            r#"{"generation":1,"live":1,"ready":1,"draining":0,"certificates":[]}"#,
            r#"{"generation":1,"live":1,"ready":1,"draining":0,"certificates":[{"site":0,"available":true}]}"#,
        ] {
            assert!(summary(s, Options::default()).is_err());
        }
    }
    #[test]
    fn options_are_unique_and_explicit() {
        for s in [
            "-c",
            "-c --check",
            "-c a -c b",
            "--json --json -c a",
            "-c a --ignore",
        ] {
            let a = s.split_whitespace().map(String::from).collect::<Vec<_>>();
            assert!(parse(&a).is_none());
        }
    }
}
