use std::process::{Command, Output};

fn check(connection: &str, poll_interval: &str, timeout: &str) -> Output {
    let dir = std::env::temp_dir().join(format!(
        "herald-check-zero-{}-{:?}",
        std::process::id(),
        std::thread::current().id()
    ));
    std::fs::create_dir(&dir).unwrap();
    let path = dir.join("config.yaml");
    let yaml = format!(
        "server: http://localhost.invalid
api_key: fixture
connection: {connection}
poll_interval: {poll_interval}
handlers:
  example:
    command: echo
    timeout: {timeout}
"
    );
    std::fs::write(&path, yaml).unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_herald-cli"))
        .arg("--config")
        .arg(&path)
        .arg("check")
        .output()
        .unwrap();
    std::fs::remove_file(path).unwrap();
    std::fs::remove_dir(dir).unwrap();
    output
}

fn assert_invalid(output: Output, field: &str) {
    assert_eq!(output.status.code(), Some(1), "{output:?}");
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains(&format!("invalid {field}")), "{output:?}");
    assert!(!String::from_utf8_lossy(&output.stdout).contains("Config valid"));
}

#[test]
fn rejects_zero_poll_interval() {
    assert_invalid(check("poll", "0s", "1s"), "poll_interval");
}

#[test]
fn rejects_zero_handler_timeout() {
    assert_invalid(check("poll", "1s", "0s"), "timeout");
    assert_invalid(check("websocket", "1s", "0"), "timeout");
}

#[test]
fn websocket_ignores_zero_poll_interval() {
    let output = check("websocket", "0s", "1s");
    assert_eq!(output.status.code(), Some(0), "{output:?}");
    assert!(String::from_utf8_lossy(&output.stdout).contains("Config valid"));
}
