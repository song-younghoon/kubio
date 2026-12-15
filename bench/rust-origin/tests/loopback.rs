//! Exercise the maintained origin on one socket, outside benchmark campaigns.
use std::{
    io::{BufRead, Read},
    net::SocketAddr,
    process::{Child, Command, Stdio},
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    net::TcpStream,
    time::timeout,
};

struct Origin(Child);

impl Drop for Origin {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

// This fixture always returns a fixed-length body. Bound both headers and body.
async fn call(
    socket: &mut BufReader<TcpStream>,
    target: &str,
    body: &[u8],
    status: u16,
) -> Vec<u8> {
    let method = if body.is_empty() { "GET" } else { "POST" };
    let request = format!(
        "{method} {target} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {}\r\n\r\n",
        body.len()
    );
    socket
        .get_mut()
        .write_all(&[request.as_bytes(), body].concat())
        .await
        .unwrap();
    let mut head = (&mut *socket).take(4096);
    let mut line = String::new();
    head.read_line(&mut line).await.unwrap();
    assert!(line.starts_with(&format!("HTTP/1.1 {status} ")), "{line}");
    let mut length = None;
    let mut close = false;
    loop {
        line.clear();
        assert_ne!(head.read_line(&mut line).await.unwrap(), 0);
        if line == "\r\n" {
            break;
        }
        let (name, value) = line.split_once(':').unwrap();
        if name.eq_ignore_ascii_case("content-length") {
            assert!(
                length
                    .replace(value.trim().parse::<usize>().unwrap())
                    .is_none()
            );
        } else if name.eq_ignore_ascii_case("connection") {
            close = value.trim().eq_ignore_ascii_case("close");
        }
    }
    assert_eq!(close, status == 413);
    let length = length.unwrap();
    assert!(length <= 1 << 20);
    let mut data = vec![0; length];
    socket.read_exact(&mut data).await.unwrap();
    data
}

#[tokio::test]
async fn loopback_contract() {
    let mut origin = Origin(
        Command::new(env!("CARGO_BIN_EXE_rust-origin"))
            .env("TOKIO_WORKER_THREADS", "2")
            .stdout(Stdio::piped())
            .spawn()
            .unwrap(),
    );
    let stdout = origin.0.stdout.take().unwrap();
    timeout(Duration::from_secs(5), async {
        let addr = tokio::task::spawn_blocking(move || {
            let mut line = String::new();
            std::io::BufReader::new(stdout.take(128))
                .read_line(&mut line)
                .unwrap();
            line.trim().parse::<SocketAddr>().unwrap()
        })
        .await
        .unwrap();
        assert!(addr.ip().is_loopback() && addr.port() >= 1024);
        let mut client = BufReader::new(TcpStream::connect(addr).await.unwrap());
        let kib = b"0123456789abcdef".repeat(64);
        assert_eq!(call(&mut client, "/", &[], 200).await, kib);
        assert_eq!(
            call(&mut client, "/api/big", &[], 200).await,
            kib.repeat(1024)
        );
        let uri = "/api/echo?x=a%2Bb";
        let body = b"a\0\xffb".repeat(1024);
        assert_eq!(
            call(&mut client, uri, &body, 200).await,
            [uri.as_bytes(), b" ", &body].concat()
        );
        for _ in 0..2 {
            let stats = call(&mut client, "/__stats", &[], 200).await;
            assert_eq!(
                serde_json::from_slice::<serde_json::Value>(&stats).unwrap(),
                serde_json::json!({"calls":3,"connections":1,"h1":3,"method":"POST","uri":uri})
            );
        }
        assert_eq!(
            call(&mut client, uri, &[0; 4097], 413).await,
            b"too large\n"
        );
        assert_eq!(client.read(&mut [0]).await.unwrap(), 0);
    })
    .await
    .expect("origin startup or request deadline");
}
