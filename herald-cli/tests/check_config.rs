use std::process::{Command, Output};

#[test]
fn check_command() {
    let dir = std::env::temp_dir().join(format!("herald-check-{}", std::process::id()));
    std::fs::create_dir(&dir).unwrap();
    let path = dir.join("config.yaml");
    let check = |handlers: &str| -> Output {
        let yaml = format!("server: http://localhost.invalid\napi_key: fixture\n{handlers}");
        std::fs::write(&path, yaml).unwrap();
        Command::new(env!("CARGO_BIN_EXE_herald-cli"))
            .arg("--config")
            .arg(&path)
            .arg("check")
            .output()
            .unwrap()
    };
    let empty = check("handlers: {}\n");
    let omitted = check("");
    let valid = check("handlers:\n  example:\n    command: echo\n");
    std::fs::remove_file(path).unwrap();
    std::fs::remove_dir(dir).unwrap();

    for output in [empty, omitted] {
        assert_eq!(output.status.code(), Some(1), "{output:?}");
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(stderr.contains("No handlers configured"), "{output:?}");
        assert!(!stderr.contains("Config valid"));
        assert!(!String::from_utf8_lossy(&output.stdout).contains("Config valid"));
    }
    assert_eq!(valid.status.code(), Some(0), "{valid:?}");
    let stdout = String::from_utf8_lossy(&valid.stdout);
    assert!(stdout.contains("Config valid"), "{valid:?}");
    assert!(stdout.contains("Handlers: 1"), "{valid:?}");
}
