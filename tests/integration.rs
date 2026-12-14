use std::process::Command;

#[test]
fn http_with_real_backend() {
    assert!(
        Command::new("python3")
            .env("KUBIO", env!("CARGO_BIN_EXE_kubio"))
            .arg("tests/core.py")
            .status()
            .unwrap()
            .success()
    );
}
