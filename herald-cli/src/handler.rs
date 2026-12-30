use std::process::{Output, Stdio};
use std::time::Duration;

use base64::Engine as _;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::process::{Child, Command};
use tokio::time::{timeout_at, Instant};

use crate::client::QueueMessage;
use crate::config::{parse_duration, FailureAction, Handler, HookConfig, HookStdinMode, StdinMode};
use crate::error::CliError;

/// Result of running a handler on a message.
pub struct HandlerResult {
    pub success: bool,
    pub stdout: String,
    pub permanent_failure: bool,
}

// Keep ownership across the timeout so we can signal and reap the direct child.
// Drain both pipes concurrently to avoid blocking a child with large output.
async fn wait_for_output(mut child: Child, limit: Duration) -> std::io::Result<Option<Output>> {
    let mut out = child.stdout.take().expect("stdout is piped");
    let mut err = child.stderr.take().expect("stderr is piped");
    let mut stdout = Vec::new();
    let mut stderr = Vec::new();
    // Reserve cleanup time inside the timeout. Starting grace at the deadline
    // lets a child that ignores TERM keep working past its allotted time.
    let deadline = Instant::now() + limit;
    #[cfg(unix)]
    let terminate_at = deadline - Duration::from_millis(25).min(limit / 10);
    #[cfg(not(unix))]
    let terminate_at = deadline;
    let result = timeout_at(terminate_at, async {
        tokio::try_join!(
            child.wait(),
            out.read_to_end(&mut stdout),
            err.read_to_end(&mut stderr)
        )
    })
    .await;

    if let Ok(result) = result {
        let (status, _, _) = result?;
        return Ok(Some(Output {
            status,
            stdout,
            stderr,
        }));
    }

    // The child may already have exited while a pipe remained open.
    if child.try_wait()?.is_none() {
        #[cfg(unix)]
        if let Some(pid) = child.id() {
            let terminate = async {
                let status = Command::new("/bin/kill")
                    .arg("-TERM")
                    .arg(pid.to_string())
                    .kill_on_drop(true)
                    .status()
                    .await?;
                if status.success() {
                    child.wait().await?;
                }
                Ok::<_, std::io::Error>(status.success())
            };
            if matches!(timeout_at(deadline, terminate).await, Ok(Ok(true))) {
                // Even a clean exit after SIGTERM is a timeout.
                return Ok(None);
            }
        }
        child.kill().await?;
    }
    Ok(None)
}

/// Execute a handler for a received message.
pub async fn run_handler(handler: &Handler, msg: &QueueMessage) -> Result<HandlerResult, CliError> {
    let timeout_dur = parse_duration(&handler.timeout);

    // Decode body from base64
    let body_bytes = base64::engine::general_purpose::STANDARD
        .decode(&msg.body)
        .unwrap_or_else(|_| msg.body.as_bytes().to_vec());

    let body_str = String::from_utf8_lossy(&body_bytes);

    // Run pre hook
    if let Some(ref pre_hook) = handler.hooks.pre {
        tracing::info!(hook = "pre", command = %pre_hook.command, "running pre hook");
        if let Err(e) = run_hook(pre_hook, msg, &body_str, "").await {
            tracing::error!(error = %e, "pre hook failed");
            return Err(CliError::Hook(format!("pre hook failed: {e}")));
        }
    }

    // Prepare stdin content
    let stdin_content = match handler.stdin {
        StdinMode::Body => body_str.to_string(),
        StdinMode::Prompt => render_template(
            handler.prompt_template.as_deref().unwrap_or("{{.body}}"),
            msg,
            &body_str,
        ),
        StdinMode::None => String::new(),
    };

    // Build command
    let mut cmd = Command::new(&handler.command);
    cmd.args(&handler.args);

    // Set environment variables with template rendering
    for (key, val) in &handler.env {
        let rendered = render_template(val, msg, &body_str);
        cmd.env(key, rendered);
    }

    // Stdin handling
    if handler.stdin != StdinMode::None {
        cmd.stdin(Stdio::piped());
    } else {
        cmd.stdin(Stdio::null());
    }
    cmd.stdout(Stdio::piped());
    cmd.stderr(Stdio::piped()).kill_on_drop(true);

    tracing::info!(
        command = %handler.command,
        message_id = %msg.message_id,
        "spawning handler"
    );

    let mut child = cmd
        .spawn()
        .map_err(|e| CliError::Handler(format!("failed to spawn '{}': {e}", handler.command)))?;

    // Write stdin
    if handler.stdin != StdinMode::None {
        if let Some(mut stdin) = child.stdin.take() {
            let content = stdin_content.clone();
            tokio::spawn(async move {
                let _ = stdin.write_all(content.as_bytes()).await;
                let _ = stdin.shutdown().await;
            });
        }
    }

    // Wait for exit with timeout
    let result = wait_for_output(child, timeout_dur).await;

    match result {
        Ok(Some(output)) => {
            let stdout = String::from_utf8_lossy(&output.stdout).to_string();
            let stderr = String::from_utf8_lossy(&output.stderr);

            if !stderr.is_empty() {
                tracing::debug!(
                    message_id = %msg.message_id,
                    stderr = %stderr,
                    "handler stderr"
                );
            }

            let success = output.status.success();
            let permanent_failure = !success && handler.on_failure == FailureAction::NackPermanent;

            tracing::info!(
                message_id = %msg.message_id,
                exit_code = output.status.code().unwrap_or(-1),
                success,
                "handler completed"
            );

            // Run post hook (failure doesn't affect ACK)
            if let Some(ref post_hook) = handler.hooks.post {
                tracing::info!(hook = "post", command = %post_hook.command, "running post hook");
                if let Err(e) = run_hook(post_hook, msg, &body_str, &stdout).await {
                    tracing::warn!(error = %e, "post hook failed (non-fatal)");
                }
            }

            Ok(HandlerResult {
                success,
                stdout,
                permanent_failure,
            })
        }
        Err(e) => Err(CliError::Handler(format!("process error: {e}"))),
        Ok(None) => {
            tracing::warn!(
                message_id = %msg.message_id,
                timeout = ?timeout_dur,
                "handler timed out"
            );
            Ok(HandlerResult {
                success: false,
                stdout: String::new(),
                permanent_failure: handler.on_failure == FailureAction::NackPermanent,
            })
        }
    }
}

/// Run a pre or post hook.
async fn run_hook(
    hook: &HookConfig,
    _msg: &QueueMessage,
    body: &str,
    handler_stdout: &str,
) -> Result<(), CliError> {
    run_hook_with_timeout(hook, body, handler_stdout, Duration::from_secs(30)).await
}

async fn run_hook_with_timeout(
    hook: &HookConfig,
    body: &str,
    handler_stdout: &str,
    hook_timeout: Duration,
) -> Result<(), CliError> {
    let stdin_content = match hook.stdin {
        HookStdinMode::Body | HookStdinMode::Payload => body.to_string(),
        HookStdinMode::Summary => handler_stdout.to_string(),
        HookStdinMode::None => String::new(),
    };

    let mut cmd = Command::new(&hook.command);
    cmd.args(&hook.args);

    if hook.stdin != HookStdinMode::None {
        cmd.stdin(Stdio::piped());
    } else {
        cmd.stdin(Stdio::null());
    }
    cmd.stdout(Stdio::piped());
    cmd.stderr(Stdio::piped()).kill_on_drop(true);

    let mut child = cmd
        .spawn()
        .map_err(|e| CliError::Hook(format!("failed to spawn '{}': {e}", hook.command)))?;

    if hook.stdin != HookStdinMode::None {
        if let Some(mut stdin) = child.stdin.take() {
            let content = stdin_content;
            tokio::spawn(async move {
                let _ = stdin.write_all(content.as_bytes()).await;
                let _ = stdin.shutdown().await;
            });
        }
    }

    let result = wait_for_output(child, hook_timeout).await;

    match result {
        Ok(Some(output)) if output.status.success() => Ok(()),
        Ok(Some(output)) => Err(CliError::Hook(format!(
            "hook '{}' exited with code {}",
            hook.command,
            output.status.code().unwrap_or(-1)
        ))),
        Err(e) => Err(CliError::Hook(format!("hook process error: {e}"))),
        Ok(None) => Err(CliError::Hook(format!(
            "hook '{}' timed out after {hook_timeout:?}",
            hook.command
        ))),
    }
}

/// Render a template string with message variables.
///
/// Variables:
///   {{.body}}         decrypted message body (UTF-8 text)
///   {{.headers}}      JSON object of provider HTTP headers
///   {{.message_id}}   unique delivery id (msg_<hex>) — scoped to endpoint+time+body
///   {{.fingerprint}}  content-addressable body hash (fp_<hex>) — use for cross-delivery dedup
///   {{.received_at}}  Herald receipt timestamp (Unix integer seconds)
fn render_template(template: &str, msg: &QueueMessage, body: &str) -> String {
    let headers_str = msg
        .headers
        .as_ref()
        .map(|h| serde_json::to_string(h).unwrap_or_default())
        .unwrap_or_default();

    template
        .replace("{{.body}}", body)
        .replace("{{.headers}}", &headers_str)
        .replace("{{.message_id}}", &msg.message_id)
        .replace("{{.fingerprint}}", &msg.fingerprint)
        .replace("{{.received_at}}", &msg.received_at.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_msg() -> QueueMessage {
        QueueMessage {
            message_id: "msg_abc123".into(),
            fingerprint: "fp_def456".into(),
            body: base64::engine::general_purpose::STANDARD.encode(b"hello world"),
            headers: Some(serde_json::json!({"content-type": "application/json"})),
            received_at: 1_234_567_890,
            deliver_count: 1,
            encryption: "service".into(),
            key_version: None,
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn timeout_allows_sigterm_cleanup_before_retry() {
        let marker = std::env::temp_dir().join(format!("term-cleanup-{}", std::process::id()));
        assert!(!marker.exists());
        let script = r#"
            open STDOUT, '>', $ARGV[0] or die $!;
            $| = 1;
            $SIG{TERM} = sub {
                print "TERM ";
                select undef, undef, undef, 0.010;
                print "clean";
                exit 0;
            };
            print "ready ";
            sleep 3;
            print "late";
        "#;
        let handler: Handler = serde_json::from_value(serde_json::json!({
            "command": "perl",
            "args": ["-e", script, marker],
            "timeout": "1s"
        }))
        .unwrap();
        let result = run_handler(&handler, &test_msg()).await.unwrap();
        let trace = std::fs::read_to_string(&marker).unwrap();
        std::fs::remove_file(marker).unwrap();
        assert_eq!(trace, "ready TERM clean");
        assert!(!result.success);
        assert!(!result.permanent_failure);
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn timeout_prevents_late_writes_across_retries() {
        check_late_writes("1.5").await;
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn timeout_stops_writes_inside_previous_grace_period() {
        check_late_writes("1.1").await;
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn timeout_stops_writes_four_ms_after_deadline() {
        check_late_writes("1.004").await;
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn timeout_stops_writes_twenty_ms_after_deadline() {
        check_late_writes("1.020").await;
    }

    #[cfg(unix)]
    async fn check_late_writes(delay: &str) {
        let marker =
            std::env::temp_dir().join(format!("late-writes-{delay}-{}", std::process::id()));
        assert!(!marker.exists());
        let handler: Handler = serde_json::from_value(serde_json::json!({
            "command": "/bin/sh",
            "args": ["-c", format!(r#"trap '' TERM; sleep {delay}; echo late >> "$1""#), "handler", marker],
            "timeout": "1s"
        }))
        .unwrap();
        let mut msg = test_msg();
        let (first, second) =
            tokio::join!(run_handler(&handler, &msg), run_handler(&handler, &msg));
        msg.deliver_count += 1;
        let retry = run_handler(&handler, &msg).await;
        for result in [first, second, retry] {
            let result = result.unwrap();
            assert!(!result.success);
            assert!(!result.permanent_failure);
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
        assert!(!marker.exists(), "handler wrote during timeout cleanup");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn timeout_stops_handler_before_retry() {
        let marker = std::env::temp_dir().join(format!("handler-{}", std::process::id()));
        assert!(!marker.exists());
        let handler: Handler = serde_json::from_value(serde_json::json!({
            "command": "/bin/sh",
            "args": ["-c", "trap '' TERM; sleep 3; echo late > \"$1\"", "handler", marker],
            "timeout": "1s"
        }))
        .unwrap();
        let result = run_handler(&handler, &test_msg()).await.unwrap();
        assert!(!result.success);
        assert!(!result.permanent_failure);
        tokio::time::sleep(Duration::from_secs(3)).await;
        assert!(!marker.exists(), "timed-out handler continued running");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn timeout_stops_hook() {
        let marker = std::env::temp_dir().join(format!("hook-{}", std::process::id()));
        assert!(!marker.exists());
        let hook = HookConfig {
            command: "/bin/sh".into(),
            args: vec![
                "-c".into(),
                "sleep 2; echo late > \"$1\"".into(),
                "hook".into(),
                marker.to_string_lossy().into_owned(),
            ],
            stdin: HookStdinMode::None,
        };
        let result = run_hook_with_timeout(&hook, "", "", Duration::from_secs(1)).await;
        assert!(matches!(result, Err(CliError::Hook(msg)) if msg.contains("timed out")));
        tokio::time::sleep(Duration::from_secs(2)).await;
        assert!(!marker.exists(), "timed-out hook continued running");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn quick_handler_returns_output() {
        let handler: Handler = serde_json::from_value(serde_json::json!({
            "command": "/bin/cat"
        }))
        .unwrap();
        let result = run_handler(&handler, &test_msg()).await.unwrap();
        assert!(result.success);
        assert_eq!(result.stdout, "hello world");
    }

    #[test]
    fn test_render_template_body() {
        let msg = test_msg();
        let result = render_template("Payload: {{.body}}", &msg, "hello world");
        assert_eq!(result, "Payload: hello world");
    }

    #[test]
    fn test_render_template_message_id() {
        let msg = test_msg();
        let result = render_template("ID: {{.message_id}}", &msg, "");
        assert_eq!(result, "ID: msg_abc123");
    }

    #[test]
    fn test_render_template_fingerprint() {
        let msg = test_msg();
        let result = render_template("FP: {{.fingerprint}}", &msg, "");
        assert_eq!(result, "FP: fp_def456");
    }

    #[test]
    fn test_render_template_received_at() {
        let msg = test_msg();
        let result = render_template("T: {{.received_at}}", &msg, "");
        assert_eq!(result, "T: 1234567890");
    }

    #[test]
    fn test_render_template_headers() {
        let msg = test_msg();
        let result = render_template("H: {{.headers}}", &msg, "");
        assert!(result.contains("content-type"));
    }

    #[test]
    fn test_render_template_multiple() {
        let msg = test_msg();
        let result = render_template(
            "Use kindex for {{.message_id}}. Body: {{.body}}",
            &msg,
            "the payload",
        );
        assert_eq!(result, "Use kindex for msg_abc123. Body: the payload");
    }
}
