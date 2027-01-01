use super::*;
use crate::config::Handler;
use serde_json::{json, Value};
use std::cell::RefCell;
use std::time::Duration;
use tokio::net::{TcpListener, TcpStream};
use tokio::time::timeout;
use tokio_tungstenite::{accept_async, WebSocketStream};

type Peer = WebSocketStream<TcpStream>;
const REGISTERED_KEY: &str = "hrl_sk_0123456789abcdef0123456789abcdef0123456789abcdef";
const KEY: &str = "fictional-stream-key";

// Server wire IDs for inbox, body "test", at 1234 seconds and one nanosecond later.
const FIRST_WIRE_ID: &str = "msg_aa617e97d59f27384b113eb877ff7b67b922e0152ba885b99f719ab781600cb8";
const SECOND_WIRE_ID: &str = "msg_d7c6517ff3cf35560e16e176ce296ed3e4f72a1be7651cf739b9413f1caeb012";

// Handler templates don't expose deliver_count. Observe it only in the scoped stream.
tokio::task_local! {
    static OBSERVED: RefCell<Vec<(QueueMessage, Outcome)>>;
}

#[derive(Debug, PartialEq, Copy, Clone)]
enum Outcome {
    Success,
    Nonzero,
    SpawnError,
}

// Observe the exact reference forwarded to the real handler, even if the
// streamer constructs a separate message at the call site.
pub(super) async fn run_handler(
    config: &Handler,
    msg: &QueueMessage,
) -> Result<crate::handler::HandlerResult, CliError> {
    let result = crate::handler::run_handler(config, msg).await;
    let _ = OBSERVED.try_with(|observed| {
        let outcome = match &result {
            Ok(hr) if hr.success => Outcome::Success,
            Ok(hr) => {
                // A timeout also returns success=false, but has empty stdout.
                assert_eq!(hr.stdout, "handler-ran");
                Outcome::Nonzero
            }
            Err(CliError::Handler(reason)) if reason.starts_with("failed to spawn") => {
                Outcome::SpawnError
            }
            Err(error) => panic!("unexpected handler error: {error}"),
        };
        observed.borrow_mut().push((msg.clone(), outcome));
    });
    result
}

async fn receive(peer: &mut Peer) -> Value {
    let frame = peer.next().await.unwrap().unwrap();
    let WsMessage::Text(text) = frame else {
        panic!("expected text, got {frame:?}");
    };
    serde_json::from_str(&text).unwrap()
}

async fn send(peer: &mut Peer, value: Value) {
    peer.send(WsMessage::Text(value.to_string().into()))
        .await
        .unwrap();
}

async fn authenticate(listener: &TcpListener, reply: Value) -> Peer {
    authenticate_with_key(listener, reply, KEY).await
}

async fn authenticate_with_key(listener: &TcpListener, reply: Value, key: &str) -> Peer {
    let (socket, _) = listener.accept().await.unwrap();
    let mut peer = accept_async(socket).await.unwrap();
    assert_eq!(
        receive(&mut peer).await,
        json!({"type":"auth","api_key":key})
    );
    send(&mut peer, reply).await;
    peer
}

fn handler(command: &str, policy: FailureAction) -> Handler {
    serde_json::from_value(json!({
        "command": command, "stdin":"none", "on_failure":policy
    }))
    .unwrap()
}

async fn session(
    handler: Handler,
    reply: Value,
    deliveries: &[(&str, u32, Outcome, Value)],
) -> Result<(), CliError> {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!(
        "ws://{}/endpoints/inbox/stream",
        listener.local_addr().unwrap()
    );
    let server = async {
        let mut peer = authenticate(&listener, reply).await;
        if !deliveries.is_empty() {
            peer.send(WsMessage::Text("{".into())).await.unwrap();
            for (id, count, _, expected) in deliveries {
                send(
                    &mut peer,
                    json!({
                        "type":"message", "message_id":id, "deliver_count":count,
                        "body":"dGVzdA==", "headers":{"source":"fixture"}, "received_at":1234
                    }),
                )
                .await;
                assert_eq!(&receive(&mut peer).await, expected);
                if expected["type"] == "ack" {
                    send(&mut peer, json!({"type":"ack_ok","message_id":id})).await;
                }
            }
            peer.close(None).await.unwrap();
        }
    };
    OBSERVED
        .scope(RefCell::default(), async {
            timeout(Duration::from_secs(5), async {
                let (result, ()) =
                    tokio::join!(run_single_stream(&url, KEY, "inbox", &handler), server);
                OBSERVED.with(|observed| {
                    let observed = observed.borrow();
                    assert_eq!(observed.len(), deliveries.len());
                    for ((msg, outcome), (id, count, expected, _)) in
                        observed.iter().zip(deliveries)
                    {
                        assert_eq!(&msg.message_id, id);
                        assert_eq!(msg.deliver_count, *count);
                        assert_eq!(msg.body, "dGVzdA==");
                        assert_eq!(msg.headers, Some(json!({"source":"fixture"})));
                        assert_eq!(msg.received_at, 1234);
                        assert_eq!(outcome, expected);
                    }
                });
                result
            })
            .await
            .expect("stream stalled")
        })
        .await
}

#[tokio::test]
async fn auth_errors_preserve_reason_and_distinguish_unexpected_replies() {
    for (reply, expected) in [
        (
            json!({"type":"auth_error","reason":"expired"}),
            "auth rejected: expired",
        ),
        (
            json!({"type":"auth_error","reason":"invalid API key"}),
            "auth rejected: invalid API key",
        ),
        (
            json!({"type":"ack_ok","message_id":"early"}),
            "unexpected auth response",
        ),
    ] {
        let error = session(handler("/usr/bin/true", FailureAction::Nack), reply, &[])
            .await
            .unwrap_err();
        let CliError::WebSocket(message) = error else {
            panic!("{error:?}")
        };
        assert_eq!(message, expected);
    }
}

#[tokio::test]
async fn malformed_json_then_two_deliveries_and_clean_close() {
    let deliveries = [
        (
            "first",
            3,
            Outcome::Success,
            json!({"type":"ack","message_id":"first"}),
        ),
        (
            "second",
            17,
            Outcome::Success,
            json!({"type":"ack","message_id":"second"}),
        ),
        (
            FIRST_WIRE_ID,
            1,
            Outcome::Success,
            json!({"type":"ack","message_id":FIRST_WIRE_ID}),
        ),
        (
            SECOND_WIRE_ID,
            2,
            Outcome::Success,
            json!({"type":"ack","message_id":SECOND_WIRE_ID}),
        ),
    ];
    session(
        handler("/usr/bin/true", FailureAction::NackPermanent),
        json!({"type":"auth_ok"}),
        &deliveries,
    )
    .await
    .unwrap();
}

#[tokio::test]
async fn nonzero_exit_and_spawn_error_follow_both_failure_policies() {
    for outcome in [Outcome::Nonzero, Outcome::SpawnError] {
        for (policy, disposition) in [
            (FailureAction::Nack, "requeue"),
            (FailureAction::NackPermanent, "dlq"),
        ] {
            let deliveries = [
                ("failed", 9),
                ("another-failure", 14),
                (FIRST_WIRE_ID, 1),
                (SECOND_WIRE_ID, 2),
            ]
            .map(|(id, count)| {
                let expected = json!({"type":"nack","message_id":id,"disposition":disposition});
                (id, count, outcome, expected)
            });
            let fixture = if outcome == Outcome::Nonzero {
                let mut fixture = handler("/bin/sh", policy);
                fixture.args = vec!["-c".into(), "printf handler-ran; exit 1".into()];
                fixture
            } else {
                handler("/dev/null/missing-handler", policy)
            };
            session(fixture, json!({"type":"auth_ok"}), &deliveries)
                .await
                .unwrap();
        }
    }
}

#[tokio::test]
async fn redelivery_and_late_ack_error_do_not_stop_the_stream() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!(
        "ws://{}/endpoints/inbox/stream",
        listener.local_addr().unwrap()
    );
    let mut fixture = handler("/bin/sh", FailureAction::Nack);
    fixture
        .env
        .insert("DELIVERY_ID".into(), "{{.message_id}}".into());
    fixture.args = vec![
        "-c".into(),
        format!(r#"printf handler-ran; test "$DELIVERY_ID" = "{SECOND_WIRE_ID}""#),
    ];
    // A requeued message can return with the same ID and a higher count.
    let deliveries = [
        (FIRST_WIRE_ID, 1, Outcome::Nonzero),
        (SECOND_WIRE_ID, 1, Outcome::Success),
        (FIRST_WIRE_ID, 2, Outcome::Nonzero),
    ];
    let server = async {
        let mut peer =
            authenticate_with_key(&listener, json!({"type":"auth_ok"}), REGISTERED_KEY).await;
        for (id, count, outcome) in deliveries {
            send(
                &mut peer,
                json!({
                    "type":"message", "message_id":id, "deliver_count":count,
                    "body":"dGVzdA==", "headers":null, "received_at":1234
                }),
            )
            .await;
            let response = receive(&mut peer).await;
            if outcome == Outcome::Success {
                assert_eq!(response, json!({"type":"ack","message_id":id}));
                // The server reports an expired in-flight lease without closing.
                send(
                    &mut peer,
                    json!({
                        "type":"error", "reason":format!("message {id} not in flight")
                    }),
                )
                .await;
            } else {
                assert_eq!(
                    response,
                    json!({"type":"nack","message_id":id,"disposition":"requeue"})
                );
            }
        }
        peer.close(None).await.unwrap();
    };
    OBSERVED
        .scope(RefCell::default(), async {
            let client = run_single_stream(&url, REGISTERED_KEY, "inbox", &fixture);
            let (result, ()) = timeout(Duration::from_secs(5), async {
                tokio::join!(client, server)
            })
            .await
            .expect("redelivery stalled");
            result.unwrap();
            OBSERVED.with(|observed| {
                let messages = observed.borrow();
                assert_eq!(messages.len(), deliveries.len());
                for ((msg, actual), (id, count, expected)) in messages.iter().zip(deliveries) {
                    assert_eq!(msg.message_id, id);
                    assert_eq!(msg.deliver_count, count);
                    assert_eq!(msg.headers, None);
                    assert_eq!(*actual, expected);
                }
            });
        })
        .await;
}

#[tokio::test]
async fn clean_close_reconnects_after_five_seconds() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let config: Config = serde_json::from_value(json!({
        "server":format!("http://{}", listener.local_addr().unwrap()),
        "api_key":KEY, "handlers":{"inbox":{"command":"/usr/bin/true"}}
    }))
    .unwrap();
    // Hold the retry until the peer has checked the requested delay.
    let (timers, mut pending) = tokio::sync::mpsc::unbounded_channel();
    let sleep = move |delay| {
        let (release, wait) = tokio::sync::oneshot::channel();
        timers.send((delay, release)).unwrap();
        async move { wait.await.unwrap() }
    };
    let server = async {
        let mut peer = authenticate(&listener, json!({"type":"auth_ok"})).await;
        peer.close(None).await.unwrap();
        let (delay, release) = pending.recv().await.unwrap();
        assert_eq!(delay, Duration::from_secs(5));
        release.send(()).unwrap();
        let rejected =
            authenticate(&listener, json!({"type":"auth_error","reason":"expired"})).await;
        drop(rejected);
        let (delay, release) = pending.recv().await.unwrap();
        assert_eq!(delay, Duration::from_secs(5));
        release.send(()).unwrap();
        let _next = authenticate(&listener, json!({"type":"auth_ok"})).await;
    };
    tokio::select! {
        result = run_with_sleep(&config, sleep) => panic!("stream stopped: {result:?}"),
        result = timeout(Duration::from_secs(8), server) => result.expect("no reconnect"),
    }
}

#[tokio::test]
async fn public_run_waits_before_reconnecting() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let config: Config = serde_json::from_value(json!({
        "server":format!("http://{}", listener.local_addr().unwrap()),
        "api_key":KEY, "handlers":{"inbox":{"command":"/usr/bin/true"}}
    }))
    .unwrap();
    let server = async {
        let mut peer = authenticate(&listener, json!({"type":"auth_ok"})).await;
        let started = std::time::Instant::now();
        peer.close(None).await.unwrap();
        let _next = authenticate(&listener, json!({"type":"auth_ok"})).await;
        let elapsed = started.elapsed();
        assert!(
            elapsed >= Duration::from_secs(5),
            "early retry after {elapsed:?}"
        );
        // Allow scheduling and loopback overhead, but catch a full extra second.
        assert!(
            elapsed < Duration::from_secs(6),
            "late retry after {elapsed:?}"
        );
    };
    tokio::select! {
        result = run(&config) => panic!("stream stopped: {result:?}"),
        result = timeout(Duration::from_secs(8), server) => result.expect("no reconnect"),
    }
}
