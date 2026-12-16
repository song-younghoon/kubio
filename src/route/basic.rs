//! Basic policy is immutable for the lifetime of a route. Only the two job
//! permits are shared across sites, connections and configuration generations.
use crate::{Body, reply};
use argon2::{Argon2, Params, PasswordHash, PasswordVerifier};
use base64::{Engine, engine::general_purpose::STANDARD};
use http::{
    HeaderValue, Response,
    header::{AUTHORIZATION, WWW_AUTHENTICATE},
    request::Parts,
};
use serde::Deserialize;
use std::{collections::HashMap, sync::Arc};
use tokio::sync::Semaphore;
use toml::Spanned;

const JOBS: usize = 2;
static AUTH_JOBS: Semaphore = Semaphore::const_new(JOBS);

pub(crate) fn auth_jobs_active() -> u64 {
    (JOBS - AUTH_JOBS.available_permits()) as u64
}

pub(crate) const USER_HEADER: &str = "x-authenticated-user";

#[derive(Clone)]
pub(crate) struct Identity(pub HeaderValue);

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Config {
    user: Option<Spanned<String>>,
    hash: Option<Spanned<String>>,
    algorithm: Option<Spanned<String>>,
    realm: Option<Spanned<String>>,
    user_header: Option<Spanned<String>>,
    users: Option<Spanned<Vec<Spanned<Account>>>>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Account {
    user: Option<Spanned<String>>,
    hash: Option<Spanned<String>>,
}

#[derive(Clone, Copy)]
enum Algorithm {
    Argon2id,
    Bcrypt,
}

impl Algorithm {
    fn valid_hash(self, value: &str, legacy: bool) -> bool {
        match self {
            Self::Argon2id => {
                let Ok(hash) = PasswordHash::new(value) else {
                    return false;
                };
                let Ok(params) = Params::try_from(&hash) else {
                    return false;
                };
                hash.algorithm.as_str() == "argon2id"
                    && hash.hash.is_some()
                    && hash.salt.is_some()
                    && (8192..=65536).contains(&params.m_cost())
                    && params.t_cost() <= 10
                    && params.p_cost() <= 8
                    && if legacy {
                        matches!(hash.version, None | Some(16 | 19))
                    } else {
                        hash.version == Some(19)
                            && hash.params.as_str()
                                == format!(
                                    "m={},t={},p={}",
                                    params.m_cost(),
                                    params.t_cost(),
                                    params.p_cost()
                                )
                    }
            }
            Self::Bcrypt => {
                // HashParts checks length, delimiters and both canonical Base64
                // components. Exclude 2x and non-digit or excessive work factors.
                matches!(
                    value.as_bytes(),
                    [
                        b'$',
                        b'2',
                        b'a' | b'b' | b'y',
                        b'$',
                        b'0'..=b'9',
                        b'0'..=b'9',
                        ..
                    ]
                ) && value
                    .parse::<bcrypt::HashParts>()
                    .is_ok_and(|p| (4..=14).contains(&p.get_cost()))
            }
        }
    }

    fn verify(self, password: &[u8], encoded: &str) -> bool {
        match self {
            Self::Argon2id => Argon2::default().verify_password(password, encoded).is_ok(),
            // The library's non_truncating_verify also refuses exactly 72 bytes.
            // Check the original length here so all 72 bytes remain usable.
            Self::Bcrypt => {
                password.len() <= 72
                    && !password.iter().any(u8::is_ascii_control)
                    && bcrypt::verify(password, encoded).unwrap_or(false)
            }
        }
    }
}

pub(super) struct Policy {
    accounts: HashMap<String, Arc<str>>,
    // Run one verification even for unknown users. Never accept its result.
    fallback: Arc<str>,
    algorithm: Algorithm,
    challenge: HeaderValue,
    pub(super) send_id: bool,
}

fn name_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b"_.@+-".contains(&b)
}

type Issue = (usize, String);

impl Config {
    pub(super) fn list_len(&self) -> Option<usize> {
        self.users.as_ref().map(|list| list.get_ref().len())
    }

    pub(super) fn prepare(raw: Spanned<Self>) -> Result<Policy, Issue> {
        let pos = raw.span().start;
        let cfg = raw.into_inner();
        let legacy = cfg.users.is_none();
        let (algorithm, list) = match cfg.users {
            None => {
                if cfg.algorithm.is_some() || cfg.realm.is_some() || cfg.user_header.is_some() {
                    return Err((
                        pos,
                        "basic_auth: use algorithm and users for new options".into(),
                    ));
                }
                let item = Account {
                    user: cfg.user,
                    hash: cfg.hash,
                };
                (Algorithm::Argon2id, vec![Spanned::new(pos..pos, item)])
            }
            Some(list) => {
                if cfg.user.is_some() || cfg.hash.is_some() {
                    return Err((pos, "basic_auth: choose user/hash or users".into()));
                }
                if !(1..=256).contains(&list.get_ref().len()) {
                    return Err((
                        list.span().start,
                        "basic_auth.users expects 1..=256 accounts".into(),
                    ));
                }
                let algorithm = match &cfg.algorithm {
                    Some(v) if v.get_ref() == "bcrypt" => Algorithm::Bcrypt,
                    Some(v) if v.get_ref() == "argon2id" => Algorithm::Argon2id,
                    other => {
                        return Err((
                            other.as_ref().map_or(pos, |v| v.span().start),
                            "basic_auth.algorithm requires bcrypt or argon2id".into(),
                        ));
                    }
                };
                (algorithm, list.into_inner())
            }
        };
        let realm = cfg.realm.as_ref().map_or("kubio", |v| v.get_ref().as_str());
        if !(1..=128).contains(&realm.len())
            || realm.trim() != realm
            || !realm.bytes().all(|b| name_byte(b) || b == b' ')
        {
            return Err((
                cfg.realm.as_ref().map_or(pos, |v| v.span().start),
                "basic_auth.realm expects a safe ASCII label, e.g. team".into(),
            ));
        }
        if let Some(field) = &cfg.user_header
            && !field.get_ref().eq_ignore_ascii_case(USER_HEADER)
        {
            return Err((
                field.span().start,
                "basic_auth.user_header only supports X-Authenticated-User".into(),
            ));
        }
        let mut accounts = HashMap::with_capacity(list.len());
        let mut fallback = None;
        for (index, entry) in list.into_iter().enumerate() {
            let at = entry.span().start;
            let item = entry.into_inner();
            let fail = |at, why: &str| (at, format!("basic_auth account {}: {why}", index + 1));
            let name = item.user.ok_or_else(|| fail(at, "missing user"))?;
            let value = item.hash.ok_or_else(|| fail(at, "missing hash"))?;
            let user = name.get_ref();
            if user.is_empty()
                || user.contains(':')
                || user.chars().any(char::is_control)
                || (!legacy && (user.len() > 128 || !user.bytes().all(name_byte)))
            {
                return Err(fail(name.span().start, "invalid user"));
            }
            if accounts.contains_key(user) {
                return Err(fail(name.span().start, "duplicate user"));
            }
            if !algorithm.valid_hash(value.get_ref(), legacy) {
                let why = match algorithm {
                    Algorithm::Argon2id => {
                        "invalid Argon2id PHC hash (m=8192..65536, t=1..10, p=1..8)"
                    }
                    Algorithm::Bcrypt => "invalid bcrypt hash (2a/2b/2y, cost 04..14)",
                };
                return Err(fail(value.span().start, why));
            }
            let hash: Arc<str> = value.into_inner().into();
            fallback.get_or_insert_with(|| hash.clone());
            accounts.insert(name.into_inner(), hash);
        }
        Ok(Policy {
            algorithm,
            accounts,
            fallback: fallback.expect("nonempty account list"),
            challenge: HeaderValue::from_str(&format!("Basic realm=\"{realm}\""))
                .expect("validated ASCII"),
            send_id: cfg.user_header.is_some(),
        })
    }
}

fn decode(req: &mut Parts) -> Option<(Vec<u8>, usize)> {
    if req.headers.get_all(AUTHORIZATION).iter().nth(1).is_some() {
        return None;
    }
    let value = req.headers.remove(AUTHORIZATION)?;
    let (scheme, data) = value.to_str().ok()?.split_once(' ')?;
    if !scheme.eq_ignore_ascii_case("basic") || data.len() > 4096 {
        return None;
    }
    let bytes = STANDARD.decode(data).ok()?;
    let index = bytes.iter().position(|b| *b == b':')?;
    Some((bytes, index))
}

async fn run_job(f: impl FnOnce() -> bool + Send + 'static) -> Result<bool, ()> {
    let permit = AUTH_JOBS.try_acquire().map_err(|_| ())?;
    tokio::task::spawn_blocking(move || {
        // Cancelling the caller must not make this slot available early.
        let _permit = permit;
        f()
    })
    .await
    .map_err(|_| ())
}

impl Policy {
    pub(super) async fn verify(&self, req: &mut Parts) -> Result<(), Response<Body>> {
        if let Some((bytes, index)) = decode(req) {
            let account = std::str::from_utf8(&bytes[..index])
                .ok()
                .and_then(|name| self.accounts.get_key_value(name));
            let hash = account.map_or(&self.fallback, |(_, h)| h).clone();
            let algorithm = self.algorithm;
            let valid = run_job(move || algorithm.verify(&bytes[index + 1..], &hash))
                .await
                .map_err(|_| reply(503, ""))?;
            if valid && let Some((name, _)) = account {
                if self.send_id {
                    let mut value = HeaderValue::from_str(name).expect("validated user");
                    value.set_sensitive(true);
                    req.extensions.insert(Identity(value));
                }
                return Ok(());
            }
        }
        let mut res = reply(401, "");
        res.headers_mut()
            .insert(WWW_AUTHENTICATE, self.challenge.clone());
        Err(res)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::route::RawRoute;
    use http::Request;
    use std::{path::Path, time::Duration};

    // Only use the salt source to make per-test input. No stable credential
    // literals, and no TOML or password-bearing values in assertion messages.
    fn ephemeral() -> String {
        bcrypt::hash(std::process::id().to_be_bytes(), 4).unwrap()[7..].replace('/', "_")
    }

    fn policy(text: &str) -> Result<Policy, Issue> {
        let Ok(route) = toml::from_str::<RawRoute>(text) else {
            panic!("invalid test syntax");
        };
        Config::prepare(route.basic_auth.unwrap())
    }

    #[test]
    fn bcrypt_validates_full_encoding_and_enforces_byte_limit() {
        let algorithm = Algorithm::Bcrypt;
        let seed = ephemeral();
        let bytes = seed.repeat(2);
        for length in [71, 72] {
            let password = &bytes.as_bytes()[..length];
            let hash = bcrypt::hash(password, 4).unwrap();
            for prefix in ["2a", "2b", "2y"] {
                let mut input = hash.clone();
                input.replace_range(1..3, prefix);
                assert!(algorithm.valid_hash(&input, false));
                assert!(algorithm.verify(password, &input));
            }
            for (range, replacement) in [
                (1..3, "2x"),
                (4..6, "+4"),
                (4..6, "03"),
                (4..6, "15"),
                (4..6, "31"),
                (28..29, "/"),
                (59..60, "/"),
                (7..8, "="),
            ] {
                let mut input = hash.clone();
                input.replace_range(range, replacement);
                assert!(!algorithm.valid_hash(&input, false));
            }
            let mut max = hash.clone();
            max.replace_range(4..6, "14");
            assert!(algorithm.valid_hash(&max, false));
            assert!(!algorithm.valid_hash(&hash[..59], false));
            assert!(!algorithm.verify(&bytes.as_bytes()[..73], &hash));
        }
        let multibyte = format!("{}한", &bytes[..69]);
        let hash = bcrypt::hash(&multibyte, 4).unwrap();
        assert!(algorithm.verify(multibyte.as_bytes(), &hash));
        assert!(!algorithm.verify(format!("{multibyte}!").as_bytes(), &hash));
    }

    #[test]
    fn account_errors_are_positioned_without_echoing_values() {
        let secret = ephemeral();
        let hash = bcrypt::hash(&secret, 4).unwrap();
        let first = format!("{{user='{secret}',hash='{hash}'}}");
        let start = format!("[basic_auth]\nalgorithm='bcrypt'\nusers=[\n{first},\n");
        let names = [
            (first.clone(), "duplicate user"),
            (
                format!("{{user='{secret}:',hash='{hash}'}}"),
                "invalid user",
            ),
            (format!("{{user='{secret}.'}}"), "missing hash"),
            (format!("{{hash='{hash}'}}"), "missing user"),
            (
                format!("{{user='{secret}.',hash='{secret}'}}"),
                "invalid bcrypt",
            ),
        ];
        for (item, why) in names {
            let text = format!("{start}{item}]");
            let Err((at, message)) = policy(&text) else {
                panic!("bad account accepted");
            };
            assert!(at >= start.len() && at < start.len() + item.len());
            assert!(message.contains("account 2") && message.contains(why));
            assert!(!message.contains(&secret) && !message.contains(&hash));
        }
        let accounts = |n: usize| {
            let list = (0..n)
                .map(|i| format!("{{user='{secret}{i}',hash='{hash}'}}"))
                .collect::<Vec<_>>()
                .join(",");
            format!("[basic_auth]\nalgorithm='bcrypt'\nusers=[{list}]")
        };
        assert!(policy(&accounts(0)).is_err());
        assert!(policy(&accounts(256)).is_ok());
        assert!(policy(&accounts(257)).is_err());
        let valid = accounts(1);
        for field in [
            "user=''",
            "hash=''",
            "user_header='Host'",
            "realm=''",
            "realm=' x'",
            "realm='bad\"value'",
        ] {
            assert!(policy(&format!("{valid}\n{field}")).is_err());
        }
        assert!(policy(&valid.replace("'bcrypt'", "'argon2id'")).is_err());
        assert!(policy(&valid.replace("'bcrypt'", "'unsupported'")).is_err());
    }

    #[test]
    fn reserved_identity_cannot_be_set_by_route_edits() {
        let name = ephemeral();
        let hash = bcrypt::hash(&name, 4).unwrap();
        let auth = format!(
            "[basic_auth]\nalgorithm='bcrypt'\nusers=[{{user='{name}',hash='{hash}'}}]\nuser_header='X-Authenticated-User'"
        );
        for change in [
            "forward_auth='http://127.0.0.1/auth'",
            "request_headers={AUTHORIZATION='x'}",
            "request_headers={X-Authenticated-User='x'}",
            "response_headers={x-authenticated-user='x'}",
            "remove_request_headers=['X-Authenticated-User']",
            "headers={X-Authenticated-User='x'}",
        ] {
            let text = format!("proxy='http://127.0.0.1'\n{change}\n{auth}");
            let Ok(route) = toml::from_str::<RawRoute>(&text) else {
                panic!("test syntax")
            };
            assert!(
                route
                    .compile(Path::new("."), &HashMap::new(), &mut vec![], true)
                    .is_err()
            );
        }
    }

    #[tokio::test]
    async fn active_jobs_survive_caller_cancellation_then_release() {
        let secret = ephemeral();
        let hash = bcrypt::hash(&secret, 4).unwrap();
        let text = format!(
            "[basic_auth]\nalgorithm='bcrypt'\nusers=[{{user='{secret}',hash='{hash}'}}]\nuser_header='X-Authenticated-User'"
        );
        let auth = policy(&text).unwrap();
        let request = |name: &str| {
            let mut req = Request::new(()).into_parts().0;
            let value = STANDARD.encode(format!("{name}:{secret}"));
            req.headers
                .insert(AUTHORIZATION, format!("Basic {value}").parse().unwrap());
            req
        };
        let wait = Duration::from_secs(5);
        let mut release = Vec::new();
        for _ in 0..JOBS {
            let (started, ack) = tokio::sync::oneshot::channel();
            let (done, barrier) = std::sync::mpsc::channel();
            let caller = tokio::spawn(run_job(move || {
                started.send(()).unwrap();
                barrier.recv_timeout(wait).is_ok()
            }));
            tokio::time::timeout(wait, ack).await.unwrap().unwrap();
            caller.abort();
            assert!(caller.await.unwrap_err().is_cancelled());
            release.push(done);
        }
        assert_eq!(auth_jobs_active(), 2);
        assert_eq!(
            auth.verify(&mut request(&secret))
                .await
                .unwrap_err()
                .status(),
            503
        );
        for done in release {
            done.send(()).unwrap();
        }
        let slots = tokio::time::timeout(wait, AUTH_JOBS.acquire_many(2))
            .await
            .unwrap()
            .unwrap();
        drop(slots);
        assert_eq!(auth_jobs_active(), 0);
        let mut req = request(&secret);
        assert!(auth.verify(&mut req).await.is_ok());
        assert!(!req.headers.contains_key(AUTHORIZATION));
        assert!(
            req.extensions
                .get::<Identity>()
                .is_some_and(|id| id.0.is_sensitive())
        );
        // A correct password for the fallback hash must not authenticate a
        // different account. Repeated Authorization lines are also refused.
        let mut repeated = request(&secret);
        repeated
            .headers
            .append(AUTHORIZATION, HeaderValue::from_static("invalid"));
        for mut req in [repeated, request(&format!("{secret}."))] {
            let refusal = auth.verify(&mut req).await.unwrap_err();
            assert_eq!(refusal.status(), 401);
            assert_eq!(refusal.headers()[WWW_AUTHENTICATE], "Basic realm=\"kubio\"");
            assert!(req.extensions.get::<Identity>().is_none());
        }
        assert_eq!(auth_jobs_active(), 0);
    }
}
