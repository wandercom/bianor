use std::process::{Output, Stdio};
use std::time::Duration;

use base64::Engine as _;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::process::{Child, Command};
use tokio::time::timeout;

use crate::client::QueueMessage;
use crate::config::{parse_duration, FailureAction, Handler, HookConfig, HookStdinMode, StdinMode};
use crate::error::CliError;

#[cfg(unix)]
const GRACE: Duration = Duration::from_millis(25);

/// Result of running a handler on a message.
pub struct HandlerResult {
    pub success: bool,
    pub stdout: String,
    pub permanent_failure: bool,
}

#[cfg(unix)]
fn signal_child(pid: u32, signal: i32) -> bool {
    extern "C" {
        fn kill(pid: i32, signal: i32) -> i32;
    }
    // SAFETY: the caller still owns the unreaped child. Only address its
    // positive PID, never a process group.
    let pid = pid as i32;
    pid > 0 && unsafe { kill(pid, signal) == 0 }
}

// A returning TERM trap can interrupt sleep and run the next instruction
// immediately. Confirm the stop before queuing TERM, since the kernel can
// deliver two pending signals in a different order.
#[cfg(any(target_os = "linux", target_os = "macos"))]
async fn stop_child(pid: u32) -> bool {
    // siginfo_t fits in 128 bytes with 8-byte alignment on the supported
    // targets. Only the leading si_signo is needed to detect a wait event.
    #[repr(C, align(8))]
    struct ChildInfo {
        signo: i32,
        rest: [u8; 124],
    }
    extern "C" {
        fn waitid(kind: i32, id: u32, info: *mut ChildInfo, options: i32) -> i32;
    }

    // signal.h and sys/wait.h for the CLI targets in SPEC.md.
    #[cfg(target_os = "macos")]
    const SIGSTOP: i32 = 17;
    #[cfg(target_os = "linux")]
    const SIGSTOP: i32 = match std::env::consts::ARCH.as_bytes() {
        b"mips" | b"mips64" | b"mips32r6" | b"mips64r6" => 23,
        b"sparc" | b"sparc64" => 17,
        _ => 19,
    };
    const P_PID: i32 = 1;
    const WNOHANG: i32 = 1;
    const WEXITED: i32 = 4;
    #[cfg(target_os = "macos")]
    const WAIT_FLAGS: i32 = 8 | 0x20; // WSTOPPED | WNOWAIT
    #[cfg(target_os = "linux")]
    const WAIT_FLAGS: i32 = 2 | 0x01000000; // WSTOPPED | WNOWAIT

    if !signal_child(pid, SIGSTOP) {
        return false;
    }
    loop {
        let mut info = ChildInfo {
            signo: 0,
            rest: [0; 124],
        };
        // SAFETY: info is a live, aligned output buffer. WNOWAIT leaves
        // ownership and reaping exclusively with Tokio's Child.
        let rc = unsafe { waitid(P_PID, pid, &mut info, WAIT_FLAGS | WEXITED | WNOHANG) };
        if rc != 0 && std::io::Error::last_os_error().kind() != std::io::ErrorKind::Interrupted {
            return false;
        }
        if rc == 0 && info.signo != 0 {
            return true;
        }
        tokio::time::sleep(Duration::from_millis(1)).await;
    }
}

#[cfg(unix)]
async fn request_termination(pid: u32, allow_cleanup: bool) -> bool {
    if !allow_cleanup {
        #[cfg(any(target_os = "linux", target_os = "macos"))]
        if !matches!(timeout(GRACE, stop_child(pid)).await, Ok(true)) {
            return false;
        }
        #[cfg(not(any(target_os = "linux", target_os = "macos")))]
        return false;
    }
    signal_child(
        pid,
        tokio::signal::unix::SignalKind::terminate().as_raw_value(),
    )
}

// Keep ownership across the timeout so we can signal and reap the direct child.
// Drain both pipes concurrently to avoid blocking a child with large output.
async fn wait_for_output(
    mut child: Child,
    input: &str,
    limit: Duration,
    allow_cleanup: bool,
) -> std::io::Result<Option<Output>> {
    let stdin = child.stdin.take();
    let mut out = child.stdout.take().expect("stdout is piped");
    let mut err = child.stderr.take().expect("stderr is piped");
    let mut stdout = Vec::new();
    let mut stderr = Vec::new();
    let result = timeout(limit, async {
        tokio::try_join!(
            child.wait(),
            out.read_to_end(&mut stdout),
            err.read_to_end(&mut stderr),
            async move {
                if let Some(mut stdin) = stdin {
                    // Children may exit successfully without consuming all input.
                    let _ = stdin.write_all(input.as_bytes()).await;
                }
                Ok::<_, std::io::Error>(())
            }
        )
    })
    .await;

    if let Ok(Ok((status, _, _, _))) = &result {
        return Ok(Some(Output {
            status: *status,
            stdout,
            stderr,
        }));
    }

    // The child may already have exited while a pipe remained open.
    if child.try_wait()?.is_none() {
        #[cfg(unix)]
        if let Some(pid) = child.id().filter(|_| result.is_err()) {
            if request_termination(pid, allow_cleanup).await
                && matches!(timeout(GRACE, child.wait()).await, Ok(Ok(_)))
            {
                // Even a clean exit after SIGTERM is a timeout.
                return Ok(None);
            }
        }
        // A concurrent exit can race the kill. Always wait before the
        // poller can refuse the message, including on pipe errors.
        if let Err(e) = child.start_kill() {
            tracing::warn!(error = %e, "waiting for child after failed kill");
        }
        child.wait().await?;
    }
    if let Ok(Err(e)) = result {
        return Err(e);
    }
    Ok(None)
}

/// Execute a handler for a received message.
///
/// A handler whose TERM trap performs cleanup and exits can opt into 25 ms
/// of execution after timeout with a literal `HERALD_SIGTERM_CLEANUP=1` in
/// its own `env` map. Other handlers and hooks stay stopped during grace.
pub async fn run_handler(handler: &Handler, msg: &QueueMessage) -> Result<HandlerResult, CliError> {
    run_handler_with_timeout(handler, msg, parse_duration(&handler.timeout)).await
}

async fn run_handler_with_timeout(
    handler: &Handler,
    msg: &QueueMessage,
    timeout_dur: Duration,
) -> Result<HandlerResult, CliError> {
    // Decode body from base64
    let body_bytes = base64::engine::general_purpose::STANDARD
        .decode(&msg.body)
        .unwrap_or_else(|_| msg.body.as_bytes().to_vec());

    let body_str = String::from_utf8_lossy(&body_bytes);

    // Run pre hook
    if let Some(ref pre_hook) = handler.hooks.pre {
        tracing::info!(hook = "pre", command = %pre_hook.command, "running pre hook");
        if let Err(e) = run_hook(pre_hook, &body_str, "").await {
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

    let child = cmd
        .spawn()
        .map_err(|e| CliError::Handler(format!("failed to spawn '{}': {e}", handler.command)))?;

    // Only the literal, local handler configuration can opt into running
    // cleanup code. Never take this decision from a rendered message value.
    let allow_cleanup = handler
        .env
        .get("HERALD_SIGTERM_CLEANUP")
        .is_some_and(|v| v == "1");
    let result = wait_for_output(child, &stdin_content, timeout_dur, allow_cleanup).await;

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
                if let Err(e) = run_hook(post_hook, &body_str, &stdout).await {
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
async fn run_hook(hook: &HookConfig, body: &str, handler_stdout: &str) -> Result<(), CliError> {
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

    let child = cmd
        .spawn()
        .map_err(|e| CliError::Hook(format!("failed to spawn '{}': {e}", hook.command)))?;

    let result = wait_for_output(child, &stdin_content, hook_timeout, false).await;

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
    async fn handler_gets_full_timeout_before_sigterm() {
        // Keep ordinary runs short. The wall-clock run exercises the real
        // default, including the interval beyond the previous 269 s cap.
        let full = std::env::var_os("HERALD_TEST_FULL_TIMEOUT").is_some();
        let seconds = if full { 300 } else { 1 };
        let mut handler: Handler = serde_json::from_value(serde_json::json!({
            "command": "perl",
            "args": ["-e", format!("sleep {}", seconds + 2)]
        }))
        .unwrap();
        assert_eq!(parse_duration(&handler.timeout), Duration::from_secs(300));
        if !full {
            handler.timeout = "1s".into();
        }
        let start = tokio::time::Instant::now();
        let result = run_handler(&handler, &test_msg()).await.unwrap();
        assert!(!result.success);
        assert!(start.elapsed() >= Duration::from_secs(seconds));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn unread_input_does_not_delay_handler_or_hook_timeout() {
        let marker = std::env::temp_dir().join(format!("unread-{}", std::process::id()));
        assert!(!marker.exists());
        let hook = HookConfig {
            command: "/bin/sh".into(),
            args: vec![
                "-c".into(),
                r#"sleep 2; echo late >> "$1""#.into(),
                "unread".into(),
                marker.to_string_lossy().into_owned(),
            ],
            stdin: HookStdinMode::Body,
        };
        let handler: Handler = serde_json::from_value(serde_json::json!({
            "command": hook.command,
            "args": hook.args,
            "timeout": "1s"
        }))
        .unwrap();
        let body = "a".repeat(4 * 1024 * 1024);
        let mut msg = test_msg();
        msg.body = base64::engine::general_purpose::STANDARD.encode(&body);
        let (result, hook_result) = tokio::join!(
            run_handler(&handler, &msg),
            run_hook_with_timeout(&hook, &body, "", Duration::from_secs(1),)
        );
        let result = result.unwrap();
        assert!(!result.success);
        assert!(!result.permanent_failure);
        assert!(matches!(hook_result, Err(CliError::Hook(msg)) if msg.contains("timed out")));
        tokio::time::sleep(Duration::from_secs(2)).await;
        assert!(!marker.exists());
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
        let mut handler: Handler = serde_json::from_value(serde_json::json!({
            "command": "perl",
            "args": ["-e", script, marker],
            "timeout": "1s"
        }))
        .unwrap();
        // A trap alone cannot tell the parent whether the child plans to
        // clean up or resume its interrupted work.
        let result = run_handler(&handler, &test_msg()).await.unwrap();
        let trace = std::fs::read_to_string(&marker).unwrap();
        std::fs::remove_file(&marker).unwrap();
        assert_eq!(trace, "ready ");
        assert!(!result.success);
        assert!(!result.permanent_failure);

        handler
            .env
            .insert("HERALD_SIGTERM_CLEANUP".into(), "1".into());
        let result = run_handler(&handler, &test_msg()).await.unwrap();
        let trace = std::fs::read_to_string(&marker).unwrap();
        std::fs::remove_file(marker).unwrap();
        assert_eq!(trace, "ready TERM clean");
        assert!(!result.success);
        assert!(!result.permanent_failure);
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn cleanup_that_overruns_grace_is_killed_before_permanent_failure() {
        let marker = std::env::temp_dir().join(format!("slow-cleanup-{}", std::process::id()));
        assert!(!marker.exists());
        let script = r#"
            open STDOUT, '>', $ARGV[0] or die $!;
            $| = 1;
            $SIG{TERM} = sub { print "TERM"; sleep 2; print " late"; exit 0 };
            sleep 3;
        "#;
        let handler: Handler = serde_json::from_value(serde_json::json!({
            "command": "perl",
            "args": ["-e", script, marker],
            "env": {"HERALD_SIGTERM_CLEANUP": "1"},
            "timeout": "1s",
            "on_failure": "nack_permanent"
        }))
        .unwrap();
        let start = tokio::time::Instant::now();
        let result = run_handler(&handler, &test_msg()).await.unwrap();
        let elapsed = start.elapsed();
        let trace = std::fs::read_to_string(&marker).unwrap();
        std::fs::remove_file(marker).unwrap();
        assert!(!result.success && result.permanent_failure);
        assert_eq!(trace, "TERM");
        assert!(elapsed >= Duration::from_secs(1) + GRACE);
        assert!(elapsed < Duration::from_secs(2));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn timeout_queues_sigterm_before_force_kill() {
        use std::os::unix::process::ExitStatusExt;

        let mut child = Command::new("perl")
            .args(["-e", "$| = 1; print 'R'; sleep 5"])
            .stdout(Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        assert_eq!(child.stdout.take().unwrap().read_u8().await.unwrap(), b'R');
        let pid = child.id().unwrap();
        assert!(timeout(GRACE, request_termination(pid, false))
            .await
            .unwrap());
        // Resume only this test child to observe which signal was pending.
        // In normal operation the stopped child stays stopped until KILL.
        assert!(child.try_wait().unwrap().is_none());
        let sent = Command::new("/bin/kill")
            .arg("-CONT")
            .arg(pid.to_string())
            .status()
            .await
            .unwrap();
        assert!(sent.success());
        let status = timeout(Duration::from_secs(1), child.wait())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(status.signal(), Some(15));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn blocked_sigterm_does_not_extend_the_work_deadline() {
        let marker = std::env::temp_dir().join(format!("blocked-term-{}", std::process::id()));
        assert!(!marker.exists());
        let script = r#"
            use POSIX qw(SIGTERM SIG_BLOCK sigprocmask sigpending);
            alarm 5;
            sigprocmask(SIG_BLOCK, POSIX::SigSet->new(SIGTERM)) or die $!;
            my $pending = POSIX::SigSet->new();
            open STDOUT, '>', $ARGV[0] or die $!;
            $| = 1;
            print "ready";
            do {
                select undef, undef, undef, 0.001;
                sigpending($pending) or die $!;
            } until $pending->ismember(SIGTERM);
            print " resumed";
        "#;
        // Even if the rendered value is "1", a message cannot authorize
        // the child to continue running during shutdown.
        let handler: Handler = serde_json::from_value(serde_json::json!({
            "command": "perl",
            "args": ["-e", script, marker],
            "env": {"HERALD_SIGTERM_CLEANUP": "{{.body}}"},
            "timeout": "1s"
        }))
        .unwrap();
        let mut msg = test_msg();
        msg.body = base64::engine::general_purpose::STANDARD.encode("1");
        let result = run_handler(&handler, &msg).await.unwrap();
        let trace = std::fs::read_to_string(&marker).unwrap();
        std::fs::remove_file(marker).unwrap();
        assert!(!result.success && !result.permanent_failure);
        assert_eq!(trace, "ready");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn retry_does_not_see_work_resumed_by_sigterm() {
        let path = std::env::temp_dir().join(format!("retry-after-term-{}", std::process::id()));
        assert!(!path.exists());
        // Use the same command and message twice. On redelivery the command
        // reports the state left by the first attempt.
        let script = r#"
            if (-e $ARGV[0]) {
                open my $state, '<', $ARGV[0] or die $!;
                print scalar <$state>;
                exit 0;
            }
            $SIG{TERM} = sub { return };
            open my $state, '>', $ARGV[0] or die $!;
            print $state "started";
            close $state or die $!;
            sleep 3;
            open my $late, '>>', $ARGV[0] or die $!;
            print $late " finished";
        "#;
        let handler: Handler = serde_json::from_value(serde_json::json!({
            "command": "perl",
            "args": ["-e", script, path],
            "timeout": "1s"
        }))
        .unwrap();
        let mut msg = test_msg();
        let first = run_handler(&handler, &msg).await.unwrap();
        msg.deliver_count += 1;
        let retry = run_handler(&handler, &msg).await.unwrap();
        std::fs::remove_file(path).unwrap();
        assert!(!first.success && !first.permanent_failure);
        assert!(retry.success);
        assert_eq!(retry.stdout, "started");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn handler_and_hook_never_write_after_message_can_be_handed_out_again() {
        check_redelivery(Duration::from_secs(1)).await;
        check_redelivery(Duration::from_millis(500)).await;
        check_redelivery(Duration::from_millis(1500)).await;
    }

    #[cfg(unix)]
    async fn check_redelivery(budget: Duration) {
        let script = r#"
            open STDOUT, '>', $ARGV[0] or die $!;
            $| = 1;
            $SIG{TERM} = sub { return };
            print "$$ ready";
            sleep 3;
            print " resumed";
            select undef, undef, undef, 0.100;
            print " late";
        "#;
        let marker = |kind: &str| {
            std::env::temp_dir().join(format!("caught-term-{kind}-{}", std::process::id()))
        };
        let paths = [marker("handler"), marker("hook")];
        assert!(paths.iter().all(|path| !path.exists()));
        let handler: Handler = serde_json::from_value(serde_json::json!({
            "command": "perl",
            "args": ["-e", script, paths[0]],
            "timeout": "1s"
        }))
        .unwrap();
        let hook = HookConfig {
            command: "perl".into(),
            args: vec![
                "-e".into(),
                script.into(),
                paths[1].to_string_lossy().into_owned(),
            ],
            stdin: HookStdinMode::None,
        };
        let msg = test_msg();
        let start = tokio::time::Instant::now();
        let (result, hook_result) = tokio::join!(
            run_handler_with_timeout(&handler, &msg, budget),
            run_hook_with_timeout(&hook, "", "", budget)
        );
        assert!(start.elapsed() >= budget);
        assert!(start.elapsed() < budget + Duration::from_millis(250));
        // At this point the poller can NACK. Even a zombie still has a PID.
        let mut traces = Vec::new();
        for path in &paths {
            let trace = std::fs::read_to_string(path).unwrap();
            let (pid, work) = trace.split_once(' ').unwrap();
            extern "C" {
                fn kill(pid: i32, signal: i32) -> i32;
            }
            // SAFETY: signal zero only checks whether the process exists.
            assert_eq!(unsafe { kill(pid.parse().unwrap(), 0) }, -1);
            assert_eq!(std::io::Error::last_os_error().raw_os_error(), Some(3)); // ESRCH
            traces.push(work.to_owned());
        }
        tokio::time::sleep(Duration::from_millis(150)).await;
        for path in paths {
            let trace = std::fs::read_to_string(&path).unwrap();
            std::fs::remove_file(path).unwrap();
            traces.push(trace.split_once(' ').unwrap().1.to_owned());
        }
        assert_eq!(
            traces, ["ready"; 4],
            "handler and hook at return and after 150 ms"
        );
        let result = result.unwrap();
        assert!(!result.success && !result.permanent_failure);
        assert!(matches!(hook_result, Err(CliError::Hook(msg)) if msg.contains("timed out")));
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
        let full = std::env::var_os("HERALD_TEST_FULL_TIMEOUT").is_some();
        let seconds = if full { 30 } else { 1 };
        let hook = HookConfig {
            command: "/bin/sh".into(),
            args: vec![
                "-c".into(),
                format!(r#"sleep {}; echo late > "$1""#, seconds + 1),
                "hook".into(),
                marker.to_string_lossy().into_owned(),
            ],
            stdin: HookStdinMode::None,
        };
        let start = tokio::time::Instant::now();
        let result = if full {
            run_hook(&hook, "", "").await
        } else {
            run_hook_with_timeout(&hook, "", "", Duration::from_secs(1)).await
        };
        assert!(start.elapsed() >= Duration::from_secs(seconds));
        assert!(matches!(result, Err(CliError::Hook(msg)) if msg.contains("timed out")));
        tokio::time::sleep(Duration::from_secs(2)).await;
        assert!(!marker.exists(), "timed-out hook continued running");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn quick_handler_accepts_maximum_timeout() {
        let handler: Handler = serde_json::from_value(serde_json::json!({
            "command": "/bin/cat",
            "timeout": "18446744073709551615s"
        }))
        .unwrap();
        let result = run_handler(&handler, &test_msg()).await.unwrap();
        assert!(result.success);
        assert_eq!(result.stdout, "hello world");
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
