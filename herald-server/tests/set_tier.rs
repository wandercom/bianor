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
fn unknown_tier_exits_one_before_redis_without_echoing_the_argument() {
    let input = "fixture-account-key";
    let text = run_failure(&["set-tier".as_ref(), "sample".as_ref(), input.as_ref()]);
    assert!(text.contains("tier"));
    assert!(!text.contains(input));
    assert!(!text.contains("Redis"));
}

#[cfg(unix)]
#[test]
fn non_utf8_tier_exits_one_without_panicking_or_echoing_raw_input() {
    use std::os::unix::ffi::OsStrExt;

    let tier = OsStr::from_bytes(b"fixture-argument\xff");
    let text = run_failure(&["set-tier".as_ref(), "sample".as_ref(), tier]);
    assert!(!text.contains("fixture-argument"));
    assert!(!text.contains("Redis"));
}

#[test]
fn server_and_valid_command_both_read_the_configured_redis_url() {
    let command = ["set-tier".as_ref(), "sample".as_ref(), "pro".as_ref()];
    for args in [&[][..], &command[..]] {
        assert!(run_failure(args).contains("invalid Redis URL"));
    }
}
