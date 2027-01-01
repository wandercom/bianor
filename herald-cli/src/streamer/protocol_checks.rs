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

#[derive(Clone, Copy)]
struct TestMessage {
    id: &'static str,
    received_at: i64,
    body: &'static str,
}

// Wire IDs for inbox use the receipt time in nanoseconds and the decoded body.
// Use different bodies so the two messages have different deduplication fingerprints.
const WIRE_A: TestMessage = TestMessage {
    id: "msg_aa617e97d59f27384b113eb877ff7b67b922e0152ba885b99f719ab781600cb8",
    received_at: 1234,
    body: "dGVzdA==",
};
const WIRE_B: TestMessage = TestMessage {
    id: "msg_e3655638a033608f52c4390aa5da194616548bf6306921f66e7ec333ba636edf",
    received_at: 1261,
    body: "bmV4dA==",
};

impl TestMessage {
    fn new(id: &'static str, received_at: i64, body: &'static str) -> Self {
        Self {
            id,
            received_at,
            body,
        }
    }

    fn frame(self, count: u32, headers: Value) -> Value {
        json!({
            "type":"message", "message_id":self.id, "deliver_count":count,
            "body":self.body, "headers":headers, "received_at":self.received_at
        })
    }

    fn assert_delivered(self, msg: &QueueMessage, count: u32) {
        assert_eq!(msg.message_id, self.id);
        assert_eq!(msg.deliver_count, count);
        assert_eq!(msg.body, self.body);
        assert_eq!(
            msg.received_at, self.received_at,
            "received_at for message {} on delivery {count}",
            self.id
        );
    }
}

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
    deliveries: &[(TestMessage, u32, Outcome, Value)],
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
            for (message, count, _, expected) in deliveries {
                send(
                    &mut peer,
                    message.frame(*count, json!({"source":"fixture"})),
                )
                .await;
                assert_eq!(&receive(&mut peer).await, expected);
                if expected["type"] == "ack" {
                    send(&mut peer, json!({"type":"ack_ok","message_id":message.id})).await;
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
                    for ((msg, outcome), (message, count, expected, _)) in
                        observed.iter().zip(deliveries)
                    {
                        message.assert_delivered(msg, *count);
                        assert_eq!(msg.headers, Some(json!({"source":"fixture"})));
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
        (TestMessage::new("first", 1137, "dGVzdA=="), 3),
        (TestMessage::new("second", 1192, "dGVzdA=="), 17),
        (WIRE_A, 1),
        (WIRE_B, 2),
    ]
    .map(|(message, count)| {
        let expected = json!({"type":"ack","message_id":message.id});
        (message, count, Outcome::Success, expected)
    });
    session(
        handler("/usr/bin/true", FailureAction::NackPermanent),
        json!({"type":"auth_ok"}),
        &deliveries,
    )
    .await
    .unwrap();
}

fn same_second_messages() -> [TestMessage; 2] {
    // On sample/inbox, "test" at +110 ms and "next" at +890 ms have distinct
    // IDs and fingerprints, but the server sends received_at in whole seconds.
    let received_at = 1_790_000_000;
    [
        TestMessage::new(
            "msg_46223006f4f2e728b32fdb86bdffb8511da35aaf0eadc3a20f55fb84fbc020b1",
            received_at,
            "dGVzdA==",
        ),
        TestMessage::new(
            "msg_8f3480a5b621e449f4f78eef0fb64c61656193b9bcc5dcf10516c0c8f0e67e3a",
            received_at,
            "bmV4dA==",
        ),
    ]
}

#[tokio::test]
async fn distinct_messages_received_in_the_same_second_both_reach_the_handler() {
    let deliveries = same_second_messages().map(|message| {
        let expected = json!({"type":"ack","message_id":message.id});
        (message, 1, Outcome::Success, expected)
    });
    session(
        handler("/usr/bin/true", FailureAction::Nack),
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
            let nack = |message: TestMessage, count| {
                let expected =
                    json!({"type":"nack","message_id":message.id,"disposition":disposition});
                (message, count, outcome, expected)
            };
            let deliveries = [
                nack(TestMessage::new("failed", 1113, "dGVzdA=="), 9),
                nack(TestMessage::new("another-failure", 1205, "dGVzdA=="), 14),
                nack(WIRE_A, 1),
                nack(WIRE_B, 2),
            ];
            let same_second = same_second_messages().map(|message| nack(message, 1));
            let fixture = if outcome == Outcome::Nonzero {
                let mut fixture = handler("/bin/sh", policy);
                fixture.args = vec!["-c".into(), "printf handler-ran; exit 1".into()];
                fixture
            } else {
                handler("/dev/null/missing-handler", policy)
            };
            for batch in [deliveries.as_slice(), same_second.as_slice()] {
                session(fixture.clone(), json!({"type":"auth_ok"}), batch)
                    .await
                    .unwrap();
            }
        }
    }
}

fn handler_accepting_only(message: TestMessage) -> Handler {
    let mut fixture = handler("/bin/sh", FailureAction::Nack);
    fixture
        .env
        .insert("DELIVERY_ID".into(), "{{.message_id}}".into());
    fixture.env.insert("ACCEPT_ID".into(), message.id.into());
    fixture.args = vec![
        "-c".into(),
        r#"printf handler-ran; test "$DELIVERY_ID" = "$ACCEPT_ID""#.into(),
    ];
    fixture
}

#[tokio::test]
async fn success_in_the_same_second_does_not_suppress_a_retry() {
    let [first, second] = same_second_messages();
    let requeue = json!({"type":"nack","message_id":first.id,"disposition":"requeue"});
    let ack = json!({"type":"ack","message_id":second.id});
    let deliveries = [
        (first, 1, Outcome::Nonzero, requeue.clone()),
        (second, 1, Outcome::Success, ack),
        (first, 2, Outcome::Nonzero, requeue),
    ];
    session(
        handler_accepting_only(second),
        json!({"type":"auth_ok"}),
        &deliveries,
    )
    .await
    .unwrap();
}

#[tokio::test]
async fn redelivery_and_late_ack_error_do_not_stop_the_stream() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!(
        "ws://{}/endpoints/inbox/stream",
        listener.local_addr().unwrap()
    );
    let fixture = handler_accepting_only(WIRE_B);
    // Requeue preserves the original receipt time as the delivery count increases.
    let deliveries = [
        (WIRE_A, 1, Outcome::Nonzero),
        (WIRE_B, 1, Outcome::Success),
        (WIRE_A, 2, Outcome::Nonzero),
    ];
    let server = async {
        let mut peer =
            authenticate_with_key(&listener, json!({"type":"auth_ok"}), REGISTERED_KEY).await;
        for (message, count, outcome) in deliveries {
            let id = message.id;
            send(&mut peer, message.frame(count, Value::Null)).await;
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
                for ((msg, actual), (message, count, expected)) in messages.iter().zip(deliveries) {
                    message.assert_delivered(msg, count);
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
