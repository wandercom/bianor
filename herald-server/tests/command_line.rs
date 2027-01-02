//! Process-level checks run by `cargo test --workspace`.

use std::ffi::OsStr;
use std::process::Command;

fn run_failure(args: &[&OsStr]) -> String {
    // An invalid URL distinguishes argument validation from Redis setup
    // without opening a socket or using the operator's environment.
    let redis_url = "invalid-url-with-fixture-password";
    let encryption_key = "a5".repeat(32);
    let output = Command::new(env!("CARGO_BIN_EXE_herald-server"))
        .env_clear()
        .env("HERALD_REDIS_URL", redis_url)
        .env("HERALD_ENCRYPTION_KEY", &encryption_key)
        .args(args)
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    let text = [output.stdout, output.stderr].concat();
    let text = String::from_utf8_lossy(&text).into_owned();
    assert!(!text.contains(redis_url));
    assert!(!text.contains(&encryption_key));
    text
}

#[test]
fn any_argument_exits_one_before_redis_without_echoing_it() {
    let text = run_failure(&["fixture-argument".as_ref()]);
    assert!(text.contains("no arguments"));
    assert!(!text.contains("fixture-argument"));
    assert!(!text.contains("Redis"));
}

#[test]
fn the_server_reads_the_configured_redis_url() {
    assert!(run_failure(&[]).contains("invalid Redis URL"));
}
