use std::ffi::OsStr;
use std::io::ErrorKind;
use std::net::TcpListener;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

struct StartupError {
    stdout: String,
    stderr: String,
    connected: bool,
}

fn startup_error(key: Option<&OsStr>, dev_mode: bool) -> StartupError {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let addr = listener.local_addr().unwrap();
    let mut command = Command::new(env!("CARGO_BIN_EXE_herald-server"));
    command
        .env_clear()
        .env("HERALD_REDIS_URL", format!("redis://{addr}/"));
    if let Some(key) = key {
        command.env("HERALD_ENCRYPTION_KEY", key);
    }
    if dev_mode {
        command.env("HERALD_DEV_MODE", "1");
    }
    let mut child = command
        .stdout(Stdio::piped())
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
    StartupError {
        stdout: String::from_utf8(output.stdout).unwrap(),
        stderr: String::from_utf8(output.stderr).unwrap(),
        connected,
    }
}

impl StartupError {
    fn assert_invalid_key(&self, key_fragment: &str) {
        let stderr = &self.stderr;
        assert!(!self.connected, "invalid key reached Redis: {stderr}");
        assert!(stderr.contains("HERALD_ENCRYPTION_KEY"), "{stderr}");
        assert!(stderr.contains("32 bytes"), "{stderr}");
        assert!(stderr.contains("64 hex"), "{stderr}");
        assert!(!stderr.contains("failed to connect to Redis"), "{stderr}");
        if !key_fragment.is_empty() {
            assert!(!self.stdout.contains(key_fragment));
            assert!(!stderr.contains(key_fragment));
        }
    }

    fn assert_redis_failure(&self) {
        let stderr = &self.stderr;
        assert!(self.connected, "expected a Redis connection: {stderr}");
        assert!(stderr.contains("failed to connect to Redis"), "{stderr}");
    }
}

fn assert_rejected_before_redis(key: &str) {
    for dev_mode in [false, true] {
        startup_error(Some(OsStr::new(key)), dev_mode).assert_invalid_key(key);
    }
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
    let key = "aB".repeat(32);
    for dev_mode in [false, true] {
        let error = startup_error(Some(OsStr::new(&key)), dev_mode);
        error.assert_redis_failure();
        assert!(!error.stdout.contains("generating ephemeral key"));
    }
}

#[cfg(unix)]
#[test]
fn rejects_non_unicode_key_even_in_dev_mode() {
    use std::os::unix::ffi::OsStrExt;

    // Keep the expected byte length and a recognizable prefix to detect leaks.
    let mut key = b"deadbeef".repeat(8);
    key[63] = 0xff;
    for dev_mode in [true, false] {
        startup_error(Some(OsStr::from_bytes(&key)), dev_mode).assert_invalid_key("deadbeef");
    }
}

#[test]
fn missing_key_uses_ephemeral_key_in_dev_mode() {
    let error = startup_error(None, true);
    error.assert_redis_failure();
    assert!(error.stdout.contains("generating ephemeral key"));
}

#[test]
fn rejects_missing_key_outside_dev_mode() {
    let error = startup_error(None, false);
    assert!(!error.connected);
    assert!(error.stderr.contains("HERALD_ENCRYPTION_KEY must be set"));
    assert!(!error.stderr.contains("failed to connect to Redis"));
}
