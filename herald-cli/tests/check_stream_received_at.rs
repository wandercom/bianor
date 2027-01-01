use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Value};
use tokio::net::{TcpListener, TcpStream};
use tokio::time::timeout;
use tokio_tungstenite::tungstenite::Message as WsMessage;
use tokio_tungstenite::{accept_async, connect_async, WebSocketStream};

type Peer = WebSocketStream<TcpStream>;

const STREAM_KEY: &str = "fictional-accept-key";
static COUNTER: AtomicUsize = AtomicUsize::new(0);

#[derive(Clone, Copy, Debug)]
struct WireMessage {
    id: &'static str,
    received_at: i64,
    body_b64: &'static str,
    body_text: &'static str,
}

impl WireMessage {
    fn frame(self, deliver_count: u32) -> Value {
        json!({
            "type": "message",
            "message_id": self.id,
            "deliver_count": deliver_count,
            "body": self.body_b64,
            "headers": {"source": "acceptance-fixture"},
            "received_at": self.received_at,
        })
    }
}

struct TempDirGuard(PathBuf);

impl TempDirGuard {
    fn new(label: &str) -> Self {
        let seq = COUNTER.fetch_add(1, Ordering::Relaxed);
        // Exercise spaces and quotes even when the system temp path has neither.
        let dir = std::env::temp_dir().join(format!(
            "herald-accept \"{label}\"-{}-{seq}",
            std::process::id()
        ));
        fs::create_dir_all(&dir).unwrap();
        Self(dir)
    }

    fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDirGuard {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

struct ChildGuard(Child);

impl Drop for ChildGuard {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

async fn recv_json(peer: &mut Peer) -> Value {
    let frame = peer.next().await.unwrap().unwrap();
    let WsMessage::Text(text) = frame else {
        panic!("expected text frame, got {frame:?}");
    };
    serde_json::from_str(&text).unwrap()
}

async fn send_json(peer: &mut Peer, value: Value) {
    peer.send(WsMessage::Text(value.to_string().into()))
        .await
        .unwrap();
}

async fn accept_authenticated(listener: &TcpListener) -> Peer {
    let (socket, _) = listener.accept().await.unwrap();
    let mut peer = accept_async(socket).await.unwrap();
    assert_eq!(
        recv_json(&mut peer).await,
        json!({"type": "auth", "api_key": STREAM_KEY})
    );
    send_json(&mut peer, json!({"type": "auth_ok"})).await;
    peer
}

fn spawn_cli_with_script(dir: &Path, server_addr: &str, script: &str) -> (ChildGuard, PathBuf) {
    fs::write(dir.join("handler.sh"), script).unwrap();

    // Keep the temp directory out of both YAML and handler template expansion.
    let config_yaml = format!(
        r#"server: http://{server_addr}
api_key: {STREAM_KEY}
connection: websocket
handlers:
  alerts:
    command: /bin/sh
    args: ["./handler.sh"]
    stdin: none
    on_failure: nack
    env:
      DELIVERY_ID: "{{{{.message_id}}}}"
      DELIVERY_AT: "{{{{.received_at}}}}"
      DELIVERY_BODY: "{{{{.body}}}}"
      OBSERVED_LOG: observed.log
      WORK_DIR: .
"#
    );
    fs::write(dir.join("config.yaml"), config_yaml).unwrap();

    let child = Command::new(env!("CARGO_BIN_EXE_herald-cli"))
        .current_dir(dir)
        .args(["--config", "config.yaml", "run"])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();

    (ChildGuard(child), dir.join("observed.log"))
}

fn verify_deliveries(
    observed: &[(String, i64, u32)],
    expected: &[(WireMessage, u32)],
) -> Result<(), String> {
    if observed.len() != expected.len() {
        return Err(format!(
            "delivery count mismatch: got {}, expected {}",
            observed.len(),
            expected.len()
        ));
    }
    for ((got_id, got_at, got_count), (msg, exp_count)) in observed.iter().zip(expected) {
        if got_id != msg.id {
            return Err(format!(
                "message_id mismatch: got {got_id}, expected {}",
                msg.id
            ));
        }
        if got_count != exp_count {
            return Err(format!(
                "deliver_count mismatch for {got_id}: got {got_count}, expected {exp_count}"
            ));
        }
        if *got_at != msg.received_at {
            return Err(format!(
                "received_at mismatch for {got_id} on delivery {exp_count}: got {got_at}, expected {}",
                msg.received_at
            ));
        }
    }
    Ok(())
}

/// Failure case described by the ticket: a client that reuses the first message's
/// `received_at` for every message (or overwrites a redelivered message's time with
/// the intervening message's time) fails per-message `received_at` verification.
#[tokio::test]
async fn client_reusing_first_received_at_fails_delivery_verification() {
    let alpha = WireMessage {
        id: "msg-alpha",
        received_at: 2041,
        body_b64: "cGluZw==",
        body_text: "ping",
    };
    let beta = WireMessage {
        id: "msg-beta",
        received_at: 2099,
        body_b64: "cG9uZw==",
        body_text: "pong",
    };
    let deliveries = [(alpha, 1u32), (beta, 1u32), (alpha, 2u32)];

    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!(
        "ws://{}/endpoints/alerts/stream",
        listener.local_addr().unwrap()
    );

    let server = async {
        let mut peer = accept_authenticated(&listener).await;
        for (msg, count) in deliveries {
            send_json(&mut peer, msg.frame(count)).await;
            assert_eq!(
                recv_json(&mut peer).await,
                json!({"type": "ack", "message_id": msg.id})
            );
            send_json(&mut peer, json!({"type": "ack_ok", "message_id": msg.id})).await;
        }
        peer.close(None).await.unwrap();
    };

    // Simulated buggy client that caches the first message's received_at and reuses it.
    let buggy_client = async {
        let (mut ws, _) = connect_async(&url).await.unwrap();
        ws.send(WsMessage::Text(
            json!({"type": "auth", "api_key": STREAM_KEY})
                .to_string()
                .into(),
        ))
        .await
        .unwrap();
        let auth_reply = ws.next().await.unwrap().unwrap();
        assert_eq!(
            serde_json::from_str::<Value>(auth_reply.to_text().unwrap()).unwrap(),
            json!({"type": "auth_ok"})
        );

        let mut cached_first_time: Option<i64> = None;
        let mut observed_reuse_first = Vec::new();
        let mut observed_stale_redelivery = Vec::new();
        let mut last_time: Option<i64> = None;

        while let Some(frame) = ws.next().await {
            match frame.unwrap() {
                WsMessage::Text(text) => {
                    let parsed: Value = serde_json::from_str(&text).unwrap();
                    if parsed["type"] == "message" {
                        let id = parsed["message_id"].as_str().unwrap().to_string();
                        let count = parsed["deliver_count"].as_u64().unwrap() as u32;
                        let wire_time = parsed["received_at"].as_i64().unwrap();

                        let reused = *cached_first_time.get_or_insert(wire_time);
                        observed_reuse_first.push((id.clone(), reused, count));

                        let redelivery_bug_time = if count > 1 {
                            last_time.unwrap_or(wire_time)
                        } else {
                            wire_time
                        };
                        observed_stale_redelivery.push((id.clone(), redelivery_bug_time, count));
                        last_time = Some(wire_time);

                        ws.send(WsMessage::Text(
                            json!({"type": "ack", "message_id": id}).to_string().into(),
                        ))
                        .await
                        .unwrap();
                    }
                }
                WsMessage::Close(_) => break,
                _ => {}
            }
        }
        (observed_reuse_first, observed_stale_redelivery)
    };

    let ((), (observed_reuse_first, observed_stale_redelivery)) =
        timeout(Duration::from_secs(5), async {
            tokio::join!(server, buggy_client)
        })
        .await
        .expect("timed out");

    let reuse_err = verify_deliveries(&observed_reuse_first, &deliveries).unwrap_err();
    assert!(
        reuse_err.contains("msg-beta") && reuse_err.contains("got 2041, expected 2099"),
        "unexpected error: {reuse_err}"
    );

    let redelivery_err = verify_deliveries(&observed_stale_redelivery, &deliveries).unwrap_err();
    assert!(
        redelivery_err.contains("msg-alpha")
            && redelivery_err.contains("delivery 2")
            && redelivery_err.contains("got 2099, expected 2041"),
        "unexpected error: {redelivery_err}"
    );
}

#[tokio::test]
async fn real_cli_delivers_distinct_received_at_and_keeps_first_on_redelivery() {
    check_cli_redelivery(2041, 2099, SendBeta::AfterNack).await;
}

#[tokio::test]
async fn real_cli_runs_the_handler_again_after_a_same_second_success() {
    let received_at = 1_790_000_000;
    check_cli_redelivery(received_at, received_at, SendBeta::BeforeNack).await;
}

enum SendBeta {
    BeforeNack,
    AfterNack,
}

async fn check_cli_redelivery(alpha_at: i64, beta_at: i64, send_beta: SendBeta) {
    let alpha = WireMessage {
        id: "msg-alpha",
        received_at: alpha_at,
        body_b64: "cGluZw==",
        body_text: "ping",
    };
    let beta = WireMessage {
        id: "msg-beta",
        received_at: beta_at,
        body_b64: "cG9uZw==",
        body_text: "pong",
    };

    let dir = TempDirGuard::new("redelivery");
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap().to_string();

    // Fail the first attempt of msg-alpha so it is NACKed (requeue), then succeed on redelivery.
    let script = r#"#!/bin/sh
printf '%s %s %s\n' "$DELIVERY_ID" "$DELIVERY_AT" "$DELIVERY_BODY" >> "$OBSERVED_LOG"
if [ "$DELIVERY_ID" = "msg-alpha" ] && [ ! -f "$WORK_DIR/alpha-seen" ]; then
    : > "$WORK_DIR/alpha-seen"
    exit 1
fi
exit 0
"#;

    let (_cli, log_path) = spawn_cli_with_script(dir.path(), &addr, script);

    timeout(Duration::from_secs(5), async {
        let mut peer = accept_authenticated(&listener).await;

        send_json(&mut peer, alpha.frame(1)).await;
        if let SendBeta::BeforeNack = send_beta {
            // The next server poll can arrive while alpha's first handler is running.
            send_json(&mut peer, beta.frame(1)).await;
        }
        assert_eq!(
            recv_json(&mut peer).await,
            json!({"type": "nack", "message_id": alpha.id, "disposition": "requeue"})
        );
        if let SendBeta::AfterNack = send_beta {
            send_json(&mut peer, beta.frame(1)).await;
        }
        assert_eq!(
            recv_json(&mut peer).await,
            json!({"type": "ack", "message_id": beta.id})
        );
        send_json(&mut peer, json!({"type": "ack_ok", "message_id": beta.id})).await;

        // The retry must run the handler even when its ACK alone would look correct.
        send_json(&mut peer, alpha.frame(2)).await;
        assert_eq!(
            recv_json(&mut peer).await,
            json!({"type": "ack", "message_id": alpha.id})
        );
        send_json(&mut peer, json!({"type": "ack_ok", "message_id": alpha.id})).await;

        peer.close(None).await.unwrap();
    })
    .await
    .expect("timed out waiting for herald-cli");

    let recorded = fs::read_to_string(&log_path).unwrap();
    let lines: Vec<&str> = recorded.lines().collect();
    assert_eq!(
        lines,
        vec![
            format!("{} {} {}", alpha.id, alpha.received_at, alpha.body_text),
            format!("{} {} {}", beta.id, beta.received_at, beta.body_text),
            format!("{} {} {}", alpha.id, alpha.received_at, alpha.body_text),
        ]
    );
}

/// Unlisted edge inputs: epoch zero (`0`), negative `i64` (`-42`), same-second distinct
/// messages, and an out-of-order older timestamp redelivered after a newer message.
#[tokio::test]
async fn real_cli_handles_epoch_zero_negative_and_out_of_order_redelivery_timestamps() {
    let newer = WireMessage {
        id: "msg-newer",
        received_at: 1_800_000_500,
        body_b64: "bmV3",
        body_text: "new",
    };
    let epoch = WireMessage {
        id: "msg-epoch",
        received_at: 0,
        body_b64: "emVybw==",
        body_text: "zero",
    };
    let pre_epoch = WireMessage {
        id: "msg-pre-epoch",
        received_at: -42,
        body_b64: "cHJl",
        body_text: "pre",
    };
    let same_second = WireMessage {
        id: "msg-same-sec",
        received_at: 1_800_000_500,
        body_b64: "c2FtZQ==",
        body_text: "same",
    };
    let older = WireMessage {
        id: "msg-older",
        received_at: 1_700_000_010,
        body_b64: "b2xk",
        body_text: "old",
    };
    let latest = WireMessage {
        id: "msg-latest",
        received_at: 1_900_000_000,
        body_b64: "bGF0ZQ==",
        body_text: "late",
    };

    let dir = TempDirGuard::new("unlisted");
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap().to_string();

    let script = r#"#!/bin/sh
printf '%s %s %s\n' "$DELIVERY_ID" "$DELIVERY_AT" "$DELIVERY_BODY" >> "$OBSERVED_LOG"
if [ "$DELIVERY_ID" = "msg-older" ] && [ ! -f "$WORK_DIR/older-seen" ]; then
    : > "$WORK_DIR/older-seen"
    exit 1
fi
exit 0
"#;

    let (_cli, log_path) = spawn_cli_with_script(dir.path(), &addr, script);

    let sequence = [
        (newer, 1u32, true),
        (epoch, 1u32, true),
        (pre_epoch, 1u32, true),
        (same_second, 1u32, true),
        (older, 1u32, false),
        (latest, 1u32, true),
        (older, 2u32, true),
    ];

    timeout(Duration::from_secs(5), async {
        let mut peer = accept_authenticated(&listener).await;
        for (msg, count, expect_ack) in sequence {
            send_json(&mut peer, msg.frame(count)).await;
            let reply = recv_json(&mut peer).await;
            if expect_ack {
                assert_eq!(reply, json!({"type": "ack", "message_id": msg.id}));
                send_json(&mut peer, json!({"type": "ack_ok", "message_id": msg.id})).await;
            } else {
                assert_eq!(
                    reply,
                    json!({"type": "nack", "message_id": msg.id, "disposition": "requeue"})
                );
            }
        }
        peer.close(None).await.unwrap();
    })
    .await
    .expect("timed out waiting for herald-cli");

    let recorded = fs::read_to_string(&log_path).unwrap();
    let lines: Vec<&str> = recorded.lines().collect();
    let expected: Vec<String> = sequence
        .iter()
        .map(|(msg, _, _)| format!("{} {} {}", msg.id, msg.received_at, msg.body_text))
        .collect();
    assert_eq!(lines, expected);
}
