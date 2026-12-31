use std::process::Command;

fn startup_error(key: &str) -> String {
    let output = Command::new(env!("CARGO_BIN_EXE_herald-server"))
        .env_clear()
        .env("HERALD_ENCRYPTION_KEY", key)
        .env("HERALD_REDIS_URL", "redis://127.0.0.1:0/")
        .output()
        .expect("run herald-server");
    assert!(!output.status.success(), "{output:?}");
    String::from_utf8(output.stderr).unwrap()
}

fn assert_rejected_before_redis(key: &str) {
    let stderr = startup_error(key);
    assert!(stderr.contains("HERALD_ENCRYPTION_KEY"), "{stderr}");
    assert!(stderr.contains("32 bytes"), "{stderr}");
    assert!(stderr.contains("64 hex"), "{stderr}");
    assert!(!stderr.contains("failed to connect to Redis"), "{stderr}");
}

#[test]
fn rejects_short_keys_before_redis() {
    assert_rejected_before_redis("abcd");
    assert_rejected_before_redis("");
    assert_rejected_before_redis(&"ab".repeat(31));
}

#[test]
fn rejects_long_keys_before_redis() {
    assert_rejected_before_redis(&"ab".repeat(64));
    assert_rejected_before_redis(&"ab".repeat(33));
}

#[test]
fn rejects_invalid_hex_before_redis() {
    assert_rejected_before_redis(&"a".repeat(63));
    assert_rejected_before_redis(&"zz".repeat(32));
}

#[test]
fn exactly_32_bytes_reaches_redis() {
    let stderr = startup_error(&"aB".repeat(32));
    assert!(stderr.contains("failed to connect to Redis"), "{stderr}");
}
