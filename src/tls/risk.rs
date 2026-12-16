//! All certificate alert thresholds live here. No I/O, per-request state or timers.
use serde::{Deserialize, Serialize};
use std::time::{Duration, Instant};

#[derive(Clone, Copy, Eq, PartialEq, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Policy {
    warning_seconds: i64,
    critical_seconds: i64,
    initial_grace_seconds: u64,
}

impl Default for Policy {
    fn default() -> Self {
        Self {
            warning_seconds: 14 * 86400,
            critical_seconds: 3 * 86400,
            initial_grace_seconds: 120,
        }
    }
}

impl Policy {
    pub fn validate(self) -> Result<(), &'static str> {
        if !(1..=31_536_000).contains(&self.warning_seconds)
            || !(1..self.warning_seconds).contains(&self.critical_seconds)
        {
            return Err(
                "server.certificate_alerts requires 1 <= critical_seconds < warning_seconds <= 31536000",
            );
        }
        if !(1..=86400).contains(&self.initial_grace_seconds) {
            return Err("server.certificate_alerts.initial_grace_seconds must be 1..86400");
        }
        Ok(())
    }

    fn limits(self, source: &str, span: i64) -> (i64, i64) {
        if source == "manual" {
            (self.warning_seconds, self.critical_seconds)
        } else {
            // A newly issued short leaf should not be urgent from birth.
            (
                self.warning_seconds.min(span / 6),
                self.critical_seconds.min(span / 12),
            )
        }
    }
}

#[derive(Clone, Copy)]
pub(super) struct Clock {
    pub utc: i64,
    pub ms: i64,
    pub tick: Instant,
}

impl Clock {
    pub fn read() -> Self {
        let now = time::OffsetDateTime::now_utc();
        Self {
            utc: now.unix_timestamp(),
            ms: now.unix_timestamp_nanos().div_euclid(1_000_000) as i64,
            tick: Instant::now(),
        }
    }

    fn until(self, time: i64) -> Duration {
        Duration::from_millis(time.saturating_mul(1000).saturating_sub(self.ms).max(0) as u64)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Risk {
    Normal = 0,
    Warning,
    Critical,
    Unavailable,
    Preparing,
    Off,
    Unmonitored,
}

impl Risk {
    pub fn alarm(self) -> bool {
        matches!(self, Self::Warning | Self::Critical | Self::Unavailable)
    }
}

// A key-free copy used by the process-wide timer. Monotonic birth belongs to
// the managed material and survives reordering and identical config reloads.
#[derive(Clone, Copy)]
pub(super) struct Facts {
    pub source: &'static str,
    pub validity: Option<(i64, i64)>,
    pub renewal: Option<i64>,
    pub retry: Option<i64>,
    pub missed: bool,
    pub failures: u64,
    pub stage: Option<&'static str>,
    pub born: Instant,
    pub version: u64,
}

#[derive(Serialize)]
pub(super) struct Assessment {
    pub observed_at: i64,
    pub risk: Risk,
    pub risk_reasons: Vec<&'static str>,
    pub action: &'static str,
    pub retry_margin_seconds: Option<i64>,
    #[serde(skip)]
    pub wake: Option<Duration>,
}

impl Assessment {
    fn boundary(&mut self, delay: Duration) {
        if !delay.is_zero() {
            self.wake = Some(self.wake.map_or(delay, |d| d.min(delay)));
        }
    }
}

impl Facts {
    pub fn assess(self, clock: Clock, policy: Policy) -> Assessment {
        use Risk::*;
        let now = clock.utc;
        let mut a = Assessment {
            observed_at: now,
            risk: Off,
            risk_reasons: vec![],
            action: "none",
            retry_margin_seconds: None,
            wake: None,
        };
        if self.source == "off" {
            return a;
        }
        let failed = self.failures != 0;
        let manual = self.source == "manual";
        let repair = match (self.source, self.stage.filter(|_| failed)) {
            ("manual", _) => "replace_pair",
            ("local", _) => "check_local_ca",
            (_, Some("storage")) => "check_storage",
            (_, Some("authorization")) => "check_challenge",
            (_, Some("candidate" | "finalization")) => "check_issuer",
            _ => "check_acme",
        };
        let Some((start, end)) = self.validity else {
            let grace = Duration::from_secs(policy.initial_grace_seconds);
            let elapsed = clock.tick.saturating_duration_since(self.born);
            if manual || elapsed >= grace {
                a.risk = Unavailable;
                a.risk_reasons.push(if manual {
                    "missing_leaf"
                } else {
                    "issuance_overdue"
                });
            } else {
                a.boundary(grace - elapsed);
                a.risk = if failed { Warning } else { Preparing };
                a.risk_reasons.push("first_issue");
            }
            if failed {
                a.risk_reasons.push("issuance_failed");
            }
            a.action = if a.risk == Preparing {
                "wait_for_issuance"
            } else {
                repair
            };
            return a;
        };
        let remaining = end.saturating_sub(now);
        a.retry_margin_seconds = self.retry.map(|t| end.saturating_sub(t));
        a.action = repair;
        if now >= end {
            a.risk = Unavailable;
            a.risk_reasons.push("expired");
        } else if now < start {
            a.risk = Unavailable;
            a.risk_reasons.push("not_yet_valid");
            a.action = "check_validity";
            a.boundary(clock.until(start.min(end)));
        } else {
            a.risk = Normal;
            let (warn, urgent) = policy.limits(self.source, end.saturating_sub(start));
            a.boundary(clock.until(end));
            if remaining <= urgent {
                a.risk = Critical;
                a.risk_reasons.push("imminent");
            } else if remaining <= warn {
                a.risk = Warning;
                a.risk_reasons.push("expiring");
                a.boundary(clock.until(end.saturating_sub(urgent)));
            } else {
                a.boundary(clock.until(end.saturating_sub(warn)));
            }
        }
        // A job can still be queued when no retry timer exists. Bound the
        // silent period to one order budget past the original renewal date.
        if !manual
            && !failed
            && a.risk != Unavailable
            && let Some(due) = self.renewal
        {
            let deadline = due.saturating_add(120);
            if now >= deadline {
                a.risk_reasons.push("renewal_delayed");
                if a.risk == Normal {
                    a.risk = Warning;
                }
            } else {
                a.boundary(clock.until(deadline));
            }
        }
        if failed {
            a.risk_reasons.push(if manual {
                "replacement_failed"
            } else {
                "renewal_failed"
            });
            if a.risk == Normal {
                a.risk = Warning;
            }
        }
        if let Some(t) = self.retry
            && now > t
        {
            a.risk_reasons.push("retry_overdue");
            if a.risk == Normal {
                a.risk = Warning;
            }
        }
        if a.retry_margin_seconds.is_some_and(|s| s <= 0) || (failed && self.missed) {
            if a.risk != Unavailable {
                a.risk = Critical;
            }
            a.risk_reasons.push("retry_at_or_after_expiry");
        }
        if a.risk == Normal {
            a.action = "none";
        }
        a
    }
}

#[cfg(test)]
mod tests {
    use super::{Risk::*, *};

    fn facts(source: &'static str) -> Facts {
        Facts {
            source,
            validity: Some((0, 24)),
            renewal: Some(16),
            retry: None,
            missed: false,
            failures: 0,
            stage: None,
            born: Instant::now(),
            version: 1,
        }
    }
    fn at(utc: i64) -> Clock {
        Clock {
            utc,
            ms: utc.saturating_mul(1000),
            tick: Instant::now(),
        }
    }
    fn eval(f: Facts, now: i64) -> Assessment {
        f.assess(at(now), Policy::default())
    }

    #[test]
    fn manual_exact_seconds_and_next_timer() {
        let p = Policy {
            warning_seconds: 6,
            critical_seconds: 3,
            initial_grace_seconds: 1,
        };
        let s = facts("manual");
        for (t, risk, next) in [
            (17, Normal, 1),
            (18, Warning, 3),
            (19, Warning, 2),
            (20, Warning, 1),
            (21, Critical, 3),
            (22, Critical, 2),
            (23, Critical, 1),
            (24, Unavailable, 0),
            (25, Unavailable, 0),
        ] {
            let a = s.assess(at(t), p);
            assert_eq!(a.risk, risk);
            assert_eq!(a.wake.map_or(0, |d| d.as_secs()), next);
        }
        let mut clock = at(17);
        clock.ms += 999;
        assert_eq!(s.assess(clock, p).wake, Some(Duration::from_millis(1)));
    }

    #[test]
    fn short_automatic_and_long_local_leaf() {
        for source in ["local", "acme"] {
            let mut f = facts(source);
            for (t, wanted) in [
                (-1, Unavailable),
                (0, Normal),
                (16, Normal),
                (19, Normal),
                (20, Warning),
                (21, Warning),
                (22, Critical),
                (23, Critical),
                (24, Unavailable),
            ] {
                assert_eq!(eval(f, t).risk, wanted);
            }
            let end = 365 * 86400;
            f.validity = Some((0, end));
            f.renewal = Some(end - 30 * 86400);
            assert_eq!(eval(f, 0).risk, Normal);
            assert_eq!(eval(f, end - 30 * 86400 + 119).risk, Normal);
            let waiting = eval(f, end - 30 * 86400 + 120);
            assert_eq!(waiting.risk, Warning);
            assert!(waiting.risk_reasons.contains(&"renewal_delayed"));
            assert_eq!(eval(f, end - 3 * 86400).risk, Critical);
            assert_eq!(eval(f, end).risk, Unavailable);
        }
    }

    #[test]
    fn retry_zero_is_urgent_and_not_a_countdown() {
        let mut f = facts("acme");
        f.failures = 1;
        for (t, expect) in [(23, Warning), (24, Critical), (31, Critical)] {
            f.retry = Some(t);
            let a = eval(f, 16);
            assert_eq!(a.risk, expect);
            assert_eq!(a.retry_margin_seconds, Some(24 - t));
        }
        f.retry = Some(14);
        assert!(eval(f, 15).risk_reasons.contains(&"retry_overdue"));
        f.retry = None;
        f.missed = true;
        assert_eq!(eval(f, 9).risk, Critical);
        assert_eq!(eval(f, 9).retry_margin_seconds, None);
        assert_eq!(eval(f, 24).risk, Unavailable);
        f.failures = 0;
        f.stage = Some("storage");
        assert_eq!(eval(f, 10).risk, Normal);
        assert_eq!(eval(f, 22).action, "check_acme");
    }

    #[test]
    fn grace_is_monotonic_including_wall_clock_jumps() {
        let mut f = facts("acme");
        f.validity = None;
        f.renewal = None;
        for (seconds, utc, want) in [
            (0, 1000, Preparing),
            (119, 5000, Preparing),
            (120, 100, Unavailable),
            (121, 50, Unavailable),
        ] {
            let mut clock = at(utc);
            clock.tick = f.born + Duration::from_secs(seconds);
            let a = f.assess(clock, Policy::default());
            assert_eq!(a.risk, want);
            assert!(!a.risk_reasons.contains(&"expired"));
        }
        f.failures = 1;
        assert_eq!(eval(f, 0).risk, Warning);
        f.source = "off";
        assert_eq!(eval(f, 55).risk, Off);
    }

    #[test]
    fn saturated_time_math_and_policy_bounds() {
        let mut f = facts("acme");
        f.validity = Some((i64::MIN, i64::MAX));
        f.retry = Some(i64::MIN);
        assert_eq!(eval(f, i64::MIN).retry_margin_seconds, Some(i64::MAX));
        f.validity = Some((i64::MIN, i64::MIN + 1));
        f.retry = Some(i64::MAX);
        let a = eval(f, i64::MAX);
        assert_eq!(a.risk, Unavailable);
        assert_eq!(a.retry_margin_seconds, Some(i64::MIN));
        for (w, c, g, ok) in [
            (2, 1, 1, true),
            (31536000, 31535999, 86400, true),
            (31536001, 1, 1, false),
            (3, 0, 1, false),
            (1, 1, 1, false),
            (3, 1, 0, false),
            (3, 1, 86401, false),
        ] {
            let p = Policy {
                warning_seconds: w,
                critical_seconds: c,
                initial_grace_seconds: g,
            };
            assert_eq!(p.validate().is_ok(), ok);
        }
    }
}
