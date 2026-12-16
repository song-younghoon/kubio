#![forbid(unsafe_code)]
mod cert_events;
mod cert_status;
mod config;
mod files;
mod lifetime;
mod proxy;
#[cfg(feature = "http3")]
mod quic;
mod route;
mod server;
mod tls;

use bytes::Bytes;
use http::Response;
use http_body_util::{BodyExt, Full, combinators::UnsyncBoxBody};
use std::{env, path::PathBuf, process::ExitCode};

type BoxError = Box<dyn std::error::Error + Send + Sync>;
type Body = UnsyncBoxBody<Bytes, BoxError>;

fn full(bytes: impl Into<Bytes>) -> Body {
    Full::new(bytes.into())
        .map_err(|e| match e {})
        .boxed_unsync()
}
fn reply(code: u16, body: impl Into<Bytes>) -> Response<Body> {
    let data = body.into();
    Response::builder()
        .status(code)
        .header("content-type", "text/plain; charset=utf-8")
        .header("content-length", data.len())
        .body(full(data))
        .unwrap()
}

fn main() -> ExitCode {
    let args: Vec<_> = env::args().skip(1).collect();
    let usage = "kubio {check|run|reload|cert reload|status|metrics|stop} -c kubio.toml";
    let mut status = None;
    let mut events = None;
    let (command, file) = match args.as_slice() {
        [version] if version == "--version" => {
            println!("kubio {}", env!("CARGO_PKG_VERSION"));
            return ExitCode::SUCCESS;
        }
        [help] if help == "--help" => {
            println!(
                "{usage}\n{}\n--check exits 0 healthy, 1 warning/preparing, 2 critical/unavailable, 3 control error, 64 invalid arguments",
                cert_status::USAGE
            );
            println!("{}", cert_events::USAGE);
            return ExitCode::SUCCESS;
        }
        [a, b, rest @ ..] if a == "cert" && b == "events" => {
            if matches!(rest,[flag] if flag=="--help") {
                println!("{}", cert_events::USAGE);
                return ExitCode::SUCCESS;
            }
            let Some((path, opts)) = cert_events::parse(rest) else {
                eprintln!("{}", cert_events::USAGE);
                return ExitCode::from(64);
            };
            events = Some(opts);
            ("cert events", path)
        }
        [a, b, rest @ ..] if a == "cert" && b == "status" => {
            if matches!(rest,[flag] if flag=="--help") {
                println!("{}", cert_status::USAGE);
                return ExitCode::SUCCESS;
            }
            let Some((path, opts)) = cert_status::parse(rest) else {
                eprintln!("{}", cert_status::USAGE);
                return ExitCode::from(64);
            };
            status = Some(opts);
            ("cert status", path)
        }
        [a, b, flag, path] if a == "cert" && b == "reload" && flag == "-c" => {
            ("cert reload", PathBuf::from(path))
        }
        [command, flag, path] if flag == "-c" => (command.as_str(), PathBuf::from(path)),
        _ => {
            eprintln!("{usage}");
            return ExitCode::from(2);
        }
    };
    let result = (|| {
        tls::install_client_provider()?;
        let file = std::path::absolute(file).map_err(|e| e.to_string())?;
        let mut builder = if command == "run" {
            let mut rt = tokio::runtime::Builder::new_multi_thread();
            rt.worker_threads(std::thread::available_parallelism().map_or(2, |n| n.get().min(8)));
            rt
        } else {
            tokio::runtime::Builder::new_current_thread()
        };
        let rt = builder.enable_all().build().map_err(|e| e.to_string())?;
        let result = rt.block_on(async {
            if let Some(opts) = events {
                return cert_events::run(&file, opts).await;
            }
            if let Some(opts) = status {
                return cert_status::run(&file, opts).await;
            }
            match command {
                "check" => {
                    config::load(&file)?;
                    println!("{} OK", file.display());
                    Ok(())
                }
                "run" => server::run(file).await,
                "reload" | "cert reload" | "status" | "metrics" | "stop" => {
                    server::command(&file, command).await
                }
                _ => Err(usage.to_string()),
            }?;
            Ok(0)
        });
        // A blocked config read must not hold process shutdown hostage.
        rt.shutdown_timeout(std::time::Duration::from_millis(100));
        result
    })();
    match result {
        Ok(code) => ExitCode::from(code),
        Err(e) => {
            eprintln!("{e}");
            if matches!(command, "cert status" | "cert events") {
                ExitCode::from(3)
            } else {
                ExitCode::FAILURE
            }
        }
    }
}

#[derive(Clone)]
pub(crate) struct TunnelLifetime {
    pub tracker: server::TunnelTracker,
    pub tasks: tokio_util::task::TaskTracker,
    pub retire: std::sync::Arc<lifetime::Retirement>,
    pub grace: std::time::Duration,
}
