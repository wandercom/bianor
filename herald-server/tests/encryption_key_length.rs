use std::io::ErrorKind;
use std::net::TcpListener;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

fn startup_error(key: &str) -> (String, bool) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let addr = listener.local_addr().unwrap();
    let mut child = Command::new(env!("CARGO_BIN_EXE_herald-server"))
        .env_clear()
        .env("HERALD_ENCRYPTION_KEY", key)
        .env("HERALD_REDIS_URL", format!("redis://{addr}/"))
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .expect("run herald-server");

    let deadline = Instant::now() + Duration::from_secs(5);
    let mut connected = false;
    loop {
        // Check the accept queue even after exit to catch a quick connect and close.
        let exited = child.try_wait().unwrap().is_some();
        match listener.accept() {
            Ok(_) => connected = true, // Drop the socket so the Redis handshake fails.
            Err(err) if err.kind() == ErrorKind::WouldBlock => {}
            Err(err) => panic!("accept Redis connection: {err}"),
        }
        if exited {
            break;
        }
        if Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            panic!("herald-server did not exit within 5 seconds");
        }
        std::thread::sleep(Duration::from_millis(5));
    }

    let output = child.wait_with_output().unwrap();
    assert!(!output.status.success(), "{output:?}");
    (String::from_utf8(output.stderr).unwrap(), connected)
}

fn assert_rejected_before_redis(key: &str) {
    let (stderr, connected) = startup_error(key);
    assert!(!connected, "invalid key reached Redis: {stderr}");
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
    let (stderr, connected) = startup_error(&"aB".repeat(32));
    assert!(connected, "valid key did not reach Redis: {stderr}");
    assert!(stderr.contains("failed to connect to Redis"), "{stderr}");
}
