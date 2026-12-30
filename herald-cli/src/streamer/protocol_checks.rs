use super::*;
use crate::config::Handler;
use serde_json::{json, Value};
use std::time::{Duration, Instant};
use tokio::net::{TcpListener, TcpStream};
use tokio::time::timeout;
use tokio_tungstenite::{accept_async, WebSocketStream};

type Peer = WebSocketStream<TcpStream>;
const KEY: &str = "fictional-stream-key";

// Handler templates don't expose deliver_count. Observe it only in the scoped stream.
tokio::task_local! {
    pub(super) static CHECK_DELIVERY: fn(&QueueMessage);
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
    let (socket, _) = listener.accept().await.unwrap();
    let mut peer = accept_async(socket).await.unwrap();
    assert_eq!(
        receive(&mut peer).await,
        json!({"type":"auth","api_key":KEY})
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
    deliveries: &[(&str, u32, Value)],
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
            for (id, count, expected) in deliveries {
                send(
                    &mut peer,
                    json!({
                        "type":"message", "message_id":id, "deliver_count":count,
                        "body":"dGVzdA==", "headers":{"source":"fixture"}, "received_at":1234
                    }),
                )
                .await;
                assert_eq!(&receive(&mut peer).await, expected);
            }
            peer.close(None).await.unwrap();
        }
    };
    timeout(Duration::from_secs(5), async {
        let (result, ()) = tokio::join!(run_single_stream(&url, KEY, "inbox", &handler), server);
        result
    })
    .await
    .expect("stream stalled")
}

#[tokio::test]
async fn auth_errors_preserve_reason_and_distinguish_unexpected_replies() {
    for (reply, expected) in [
        (
            json!({"type":"auth_error","reason":"expired"}),
            "auth rejected: expired",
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
        ("first", 3, json!({"type":"ack","message_id":"first"})),
        ("second", 17, json!({"type":"ack","message_id":"second"})),
    ];
    CHECK_DELIVERY
        .scope(
            |msg| {
                assert_eq!(
                    msg.deliver_count,
                    match msg.message_id.as_str() {
                        "first" => 3,
                        "second" => 17,
                        other => panic!("unexpected delivery {other}"),
                    }
                );
                assert_eq!(msg.body, "dGVzdA==");
                assert_eq!(msg.headers, Some(json!({"source":"fixture"})));
                assert_eq!(msg.received_at, 1234);
            },
            session(
                handler("/usr/bin/true", FailureAction::NackPermanent),
                json!({"type":"auth_ok"}),
                &deliveries,
            ),
        )
        .await
        .unwrap();
}

#[tokio::test]
async fn nonzero_exit_and_spawn_error_follow_both_failure_policies() {
    for command in ["/usr/bin/false", "/dev/null/missing-handler"] {
        for (policy, disposition) in [
            (FailureAction::Nack, "requeue"),
            (FailureAction::NackPermanent, "dlq"),
        ] {
            let expected = json!({"type":"nack","message_id":"failed","disposition":disposition});
            session(
                handler(command, policy),
                json!({"type":"auth_ok"}),
                &[("failed", 9, expected)],
            )
            .await
            .unwrap();
        }
    }
}

#[tokio::test]
async fn clean_close_reconnects_after_five_seconds() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let config: Config = serde_json::from_value(json!({
        "server":format!("http://{}", listener.local_addr().unwrap()),
        "api_key":KEY, "handlers":{"inbox":{"command":"/usr/bin/true"}}
    }))
    .unwrap();
    let server = async {
        let mut peer = authenticate(&listener, json!({"type":"auth_ok"})).await;
        let start = Instant::now();
        peer.close(None).await.unwrap();
        let _next = authenticate(&listener, json!({"type":"auth_ok"})).await;
        let elapsed = start.elapsed();
        assert!(
            (Duration::from_millis(4900)..Duration::from_millis(5300)).contains(&elapsed),
            "reconnected after {elapsed:?}"
        );
    };
    tokio::select! {
        result = run(&config) => panic!("stream stopped: {result:?}"),
        result = timeout(Duration::from_secs(8), server) => result.expect("no reconnect"),
    }
}
