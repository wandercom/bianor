use std::collections::{HashMap, VecDeque};
use std::time::Duration;

use axum::extract::ws::{Message as WsMessage, WebSocket, WebSocketUpgrade};
use axum::extract::{Path, State};
use axum::response::IntoResponse;
use base64::Engine as _;
use redis::AsyncCommands;
use serde::{Deserialize, Serialize};
use tokio::time::{sleep, sleep_until, timeout, Instant};

use crate::auth;
use crate::crypto;
use crate::error::HeraldError;
use crate::queue;
use crate::state::AppState;

const AUTH_TIMEOUT: Duration = Duration::from_secs(5);
const POLL_INTERVAL: Duration = Duration::from_secs(1);
const VISIBILITY: Duration = Duration::from_secs(300);
const CLOSE_TIMEOUT: Duration = Duration::from_secs(5);
const MAX_PENDING: usize = 32;

#[derive(Debug, Deserialize, Default, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum NackDisposition {
    #[default]
    Requeue,
    Dlq,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "type")]
#[serde(rename_all = "snake_case")]
enum ClientMessage {
    Auth {
        api_key: String,
    },
    Ack {
        message_id: String,
    },
    Nack {
        message_id: String,
        #[serde(default)]
        disposition: NackDisposition,
    },
    Heartbeat {
        message_id: String,
    },
}

#[derive(Debug, Serialize)]
#[serde(tag = "type")]
#[serde(rename_all = "snake_case")]
enum ServerMessage {
    AuthOk,
    AuthError { reason: String },
    Message(Delivery),
    AckOk { message_id: String },
    Error { reason: String },
}

#[derive(Debug, Serialize)]
struct Delivery {
    message_id: String,
    body: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    headers: Option<serde_json::Value>,
    /// Unix integer seconds since epoch.
    received_at: i64,
    deliver_count: u32,
}

/// WS /endpoints/:endpoint_name/stream — WebSocket streaming endpoint
pub async fn websocket_handler(
    State(state): State<AppState>,
    Path(endpoint_name): Path<String>,
    ws: WebSocketUpgrade,
) -> impl IntoResponse {
    ws.on_upgrade(move |socket| handle_socket(socket, state, endpoint_name))
}

async fn handle_socket(mut socket: WebSocket, state: AppState, endpoint_name: String) {
    // C006: First-message authentication — no API keys in query params
    let account = match authenticate(&mut socket, &state).await {
        Ok(Some(account)) => account,
        Ok(None) => return, // Socket closed during auth
        Err(reason) => {
            let msg = ServerMessage::AuthError { reason };
            let _ = send_json(&mut socket, &msg).await;
            return;
        }
    };

    // Check WebSocket permission
    if !account.tier.limits().websocket_allowed {
        let msg = ServerMessage::AuthError {
            reason: "WebSocket not available on your tier".into(),
        };
        let _ = send_json(&mut socket, &msg).await;
        return;
    }

    // Send auth confirmation
    if send_json(&mut socket, &ServerMessage::AuthOk)
        .await
        .is_err()
    {
        return;
    }

    tracing::info!(
        customer_id = %account.customer_id,
        endpoint = %endpoint_name,
        "WebSocket connected"
    );

    let mut conn = state.redis.clone();
    let mut leases = HashMap::new();
    let mut input = StreamInput::default();
    let mut next_poll = Instant::now() + POLL_INTERVAL;
    loop {
        let buffered = !input.pending.is_empty();
        let command = if buffered {
            input.pending.pop_front()
        } else if input.closed {
            return;
        } else {
            // A keepalive or malformed frame must not restart the poll timer.
            tokio::select! {
                biased;
                _ = sleep_until(next_poll) => None,
                msg = input.read_command(&mut socket) => match msg {
                    Some(msg) => Some(msg),
                    None => return,
                },
            }
        };

        let status = check_stream_key(&mut conn, &account, &mut socket, &mut input).await;
        let retried = match status {
            KeyStatus::Valid { retried } => retried,
            KeyStatus::Closed => return,
            KeyStatus::Revoked | KeyStatus::Disconnected => {
                close_stream(&mut socket, matches!(status, KeyStatus::Revoked)).await;
                return;
            }
        };

        if let Some(msg) = command {
            if let Some(reply) = handle_client_message(
                &mut conn,
                &account,
                &endpoint_name,
                msg,
                &mut leases,
                buffered || retried,
            )
            .await
            {
                if !input.closed && send_json(&mut socket, &reply).await.is_err() {
                    return;
                }
            }
            continue;
        }

        // Start the local deadline before Redis sets the visibility timeout.
        // Time spent fetching and sending consumes part of the lease.
        let now = Instant::now();
        next_poll = now + POLL_INTERVAL;
        leases.retain(|_, expires| *expires > now);
        if input.closed || !input.pending.is_empty() {
            // Drain commands before a new fetch can replace their original leases.
            continue;
        }
        let messages = match queue::fetch(
            &mut conn,
            &account.customer_id,
            &endpoint_name,
            1,
            VISIBILITY.as_secs(),
        )
        .await
        {
            Ok(msgs) => msgs,
            Err(e) => {
                tracing::error!(error = %e, "fetch error in WebSocket loop");
                continue;
            }
        };

        for msg in messages {
            // queue::fetch returns empty bytes for both invalid Base64 and
            // an empty payload. Only the latter is stored as an empty string.
            let stored_body: Option<String> = if msg.encryption == "none" && msg.body.is_empty() {
                match conn.hget(format!("meta:{}", msg.message_id), "body").await {
                    Ok(value) => value,
                    Err(e) => {
                        tracing::error!(error = %e, "failed to verify empty WebSocket body");
                        continue;
                    }
                }
            } else {
                None
            };
            let Some(server_msg) = delivery_frame(
                &state.config.service_encryption_key,
                &msg,
                stored_body.as_deref(),
                account.tier.limits().headers_included,
            ) else {
                continue;
            };

            if send_json(&mut socket, &server_msg).await.is_err() {
                return;
            }
            leases.insert(msg.message_id, now + VISIBILITY);
        }
    }
}

enum Action {
    Ack,
    Nack(NackDisposition),
    Heartbeat,
}

// Retain only a validated ID and action or a fixed error, never another
// auth frame or an arbitrarily large invalid ID while Redis is unavailable.
struct Command {
    raw_id: String,
    action: Action,
}

impl TryFrom<ClientMessage> for Command {
    type Error = String;

    fn try_from(msg: ClientMessage) -> Result<Self, String> {
        let (id, action) = match msg {
            ClientMessage::Ack { message_id } => (message_id, Action::Ack),
            ClientMessage::Nack {
                message_id,
                disposition,
            } => (message_id, Action::Nack(disposition)),
            ClientMessage::Heartbeat { message_id } => (message_id, Action::Heartbeat),
            ClientMessage::Auth { .. } => return Err("already authenticated".into()),
        };
        let raw_id = crypto::parse_wire_message_id(&id).map_err(|e| e.to_string())?;
        Ok(Self { raw_id, action })
    }
}

#[derive(Default)]
struct StreamInput {
    pending: VecDeque<Result<Command, String>>,
    closed: bool,
}

impl StreamInput {
    async fn read_command(&mut self, socket: &mut WebSocket) -> Option<Result<Command, String>> {
        loop {
            match socket.recv().await? {
                Ok(WsMessage::Text(text)) => {
                    if let Ok(msg) = serde_json::from_str::<ClientMessage>(&text) {
                        return Some(msg.try_into());
                    }
                }
                Ok(WsMessage::Close(_)) => {
                    self.closed = true;
                    return None;
                }
                Err(_) => return None,
                _ => {}
            }
            // Give the deadline a turn even if more frames are already buffered.
            tokio::task::yield_now().await;
        }
    }

    // Race only against the retry timer or lookup. Once full, leave further
    // frames in the transport until the handler can drain the backlog.
    async fn read_until_closed(&mut self, socket: &mut WebSocket) {
        while self.pending.len() < MAX_PENDING {
            let Some(command) = self.read_command(socket).await else {
                return;
            };
            self.pending.push_back(command);
        }
        std::future::pending().await
    }
}

async fn close_stream(socket: &mut WebSocket, revoked: bool) {
    // Bound shutdown even if the peer stops reading. Normal deliveries may
    // take longer than this to flush to a slow reader.
    let _ = timeout(CLOSE_TIMEOUT, async {
        if revoked {
            let msg = ServerMessage::Error {
                reason: "API key is no longer valid".into(),
            };
            let _ = send_json(socket, &msg).await;
        }
        let _ = socket.send(WsMessage::Close(None)).await;
    })
    .await;
}

enum KeyStatus {
    Valid { retried: bool },
    Revoked,
    Disconnected,
    Closed,
}

async fn check_stream_key(
    conn: &mut redis::aio::MultiplexedConnection,
    account: &auth::Account,
    socket: &mut WebSocket,
    input: &mut StreamInput,
) -> KeyStatus {
    let mut retried = false;
    loop {
        if retried {
            tokio::select! {
                biased;
                _ = sleep(POLL_INTERVAL) => {}
                _ = input.read_until_closed(socket) => return KeyStatus::Closed,
            }
        }

        let lookup = timeout(AUTH_TIMEOUT, auth::lookup_account(conn, &account.api_key));
        tokio::pin!(lookup);
        let result = tokio::select! {
            biased;
            result = &mut lookup => result,
            _ = input.read_until_closed(socket), if !input.closed => {
                // EOF cancels the lookup. An orderly Close follows the commands
                // already received, so let their in-progress check finish.
                if !input.closed {
                    return KeyStatus::Closed;
                }
                lookup.await
            }
        };
        match result {
            Ok(Ok(current)) if current.customer_id == account.customer_id => {
                return KeyStatus::Valid { retried };
            }
            _ if input.closed => return KeyStatus::Closed,
            Ok(Ok(_)) | Ok(Err(HeraldError::Unauthorized(_))) => return KeyStatus::Revoked,
            Ok(Err(HeraldError::Redis(err))) if err.is_unrecoverable_error() => {
                // Never resume delivery on a connection separate from the reaper.
                return KeyStatus::Disconnected;
            }
            _ => retried = true,
        }
    }
}

/// First-message authentication with Redis lookup.
async fn authenticate(
    socket: &mut WebSocket,
    state: &AppState,
) -> Result<Option<auth::Account>, String> {
    let auth_result = timeout(AUTH_TIMEOUT, socket.recv()).await;

    match auth_result {
        Ok(Some(Ok(WsMessage::Text(text)))) => {
            let msg: ClientMessage = serde_json::from_str(&text)
                .map_err(|_| "expected JSON auth message".to_string())?;

            match msg {
                ClientMessage::Auth { api_key } => {
                    let mut conn = state.redis.clone();
                    match auth::lookup_account(&mut conn, &api_key).await {
                        Ok(account) => Ok(Some(account)),
                        Err(_) => Err("invalid API key".to_string()),
                    }
                }
                _ => Err("first message must be type: auth".to_string()),
            }
        }
        Ok(Some(Ok(WsMessage::Close(_)))) | Ok(None) => Ok(None),
        Ok(Some(Err(e))) => Err(format!("WebSocket error: {e}")),
        Err(_) => Err("authentication timeout (5 seconds)".to_string()),
        _ => Err("unexpected message type".to_string()),
    }
}

async fn handle_client_message(
    conn: &mut redis::aio::MultiplexedConnection,
    account: &auth::Account,
    endpoint_name: &str,
    command: Result<Command, String>,
    leases: &mut HashMap<String, Instant>,
    deferred: bool,
) -> Option<ServerMessage> {
    let Command { raw_id, action } = match command {
        Ok(cmd) => cmd,
        Err(reason) => return Some(ServerMessage::Error { reason }),
    };
    let not_in_flight = || ServerMessage::Error {
        reason: format!("message {} not in flight", crypto::wire_message_id(&raw_id)),
    };
    // Redelivery reuses the ID. Measure the original lease from delivery,
    // never from the start of an outage. Unknown leases cannot be retried.
    let now = Instant::now();
    let expired = leases.get(&raw_id).map_or(deferred, |&end| end <= now);
    if expired {
        return Some(not_in_flight());
    }

    let customer = &account.customer_id;
    match action {
        Action::Ack => {
            leases.remove(&raw_id);
            let reply = match queue::ack(conn, customer, endpoint_name, &raw_id).await {
                Ok(true) => ServerMessage::AckOk {
                    message_id: crypto::wire_message_id(&raw_id),
                },
                Ok(false) => not_in_flight(),
                Err(e) => ServerMessage::Error {
                    reason: e.to_string(),
                },
            };
            return Some(reply);
        }
        Action::Nack(disposition) => {
            leases.remove(&raw_id);
            let permanent = disposition == NackDisposition::Dlq;
            let _ = queue::nack(conn, customer, endpoint_name, &raw_id, permanent, 3).await;
        }
        Action::Heartbeat => match queue::heartbeat(conn, &raw_id, VISIBILITY.as_secs()).await {
            Ok(true) => {
                if let Some(expires) = leases.get_mut(&raw_id) {
                    *expires = now + VISIBILITY;
                }
            }
            Ok(false) => {
                leases.remove(&raw_id);
            }
            Err(_) => {}
        },
    }
    None
}

fn delivery_frame(
    key: &[u8; 32],
    msg: &queue::Message,
    stored_body: Option<&str>,
    include_headers: bool,
) -> Option<ServerMessage> {
    if msg.encryption == "none" && crypto::fingerprint(&msg.body) != msg.fingerprint {
        tracing::error!(message_id = %msg.message_id, "plaintext WebSocket body fingerprint mismatch");
        return None;
    }
    let body_b64 = encode_body(key, &msg.encryption, &msg.body, stored_body)?;

    let headers = if include_headers {
        msg.headers
            .as_ref()
            .and_then(|h| base64::engine::general_purpose::STANDARD.decode(h).ok())
            .and_then(|encrypted| crypto::decrypt(key, &encrypted).ok())
            .and_then(|decrypted| String::from_utf8(decrypted).ok())
            .and_then(|json_str| serde_json::from_str(&json_str).ok())
    } else {
        None
    };

    Some(ServerMessage::Message(Delivery {
        message_id: crypto::wire_message_id(&msg.message_id),
        body: body_b64,
        headers,
        received_at: queue::nanos_to_seconds(msg.received_at),
        deliver_count: msg.deliver_count,
    }))
}

fn encode_body(
    key: &[u8; 32],
    encryption: &str,
    body: &[u8],
    stored_body: Option<&str>,
) -> Option<String> {
    if encryption == "none" {
        if body.is_empty() && stored_body != Some("") {
            tracing::error!("invalid or missing plaintext WebSocket body");
            return None;
        }
        return Some(base64::engine::general_purpose::STANDARD.encode(body));
    }

    match crypto::decrypt(key, body) {
        Ok(bytes) => Some(base64::engine::general_purpose::STANDARD.encode(bytes)),
        Err(e) => {
            tracing::error!(error = %e, "decrypt error");
            None
        }
    }
}

#[cfg(test)]
mod delivery_behavior;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plaintext_delivery_checks_the_original_fingerprint() {
        let mut msg = queue::Message {
            message_id: "sample".into(),
            fingerprint: crypto::fingerprint(b"hello"),
            endpoint: "sample".into(),
            headers: None,
            body: b"hello".to_vec(),
            encryption: "none".into(),
            key_version: None,
            received_at: 0,
            deliver_count: 1,
        };
        let frame = delivery_frame(&[7; 32], &msg, None, false).unwrap();
        let json = serde_json::to_value(frame).unwrap();
        assert_eq!(json["type"], "message");
        assert_eq!(json["body"], "aGVsbG8=");

        msg.body = base64::engine::general_purpose::STANDARD
            .decode("aGVsbG4=")
            .unwrap();
        assert!(delivery_frame(&[7; 32], &msg, None, false).is_none());
    }

    #[test]
    fn malformed_plaintext_is_not_delivered_as_empty() {
        let stored = "!!!";
        // Mirror queue::fetch's fallback on invalid Base64.
        let body = base64::engine::general_purpose::STANDARD
            .decode(stored)
            .unwrap_or_default();
        assert!(encode_body(&[7; 32], "none", &body, Some(stored)).is_none());
    }

    #[test]
    fn empty_plaintext_requires_an_explicit_empty_body() {
        assert_eq!(
            encode_body(&[7; 32], "none", b"", Some("")).as_deref(),
            Some("")
        );
        assert!(encode_body(&[7; 32], "none", b"", None).is_none());
    }

    #[test]
    fn unencrypted_body_preserves_exact_bytes() {
        let body = b"\x00\xffhello\r\n";
        assert_eq!(
            encode_body(&[7; 32], "none", body, None).unwrap(),
            base64::engine::general_purpose::STANDARD.encode(body)
        );
    }

    #[test]
    fn service_body_is_decrypted_before_encoding() {
        let key = [7; 32];
        let body = crypto::encrypt(&key, b"hello").unwrap();
        assert_eq!(
            encode_body(&key, "service", &body, None).unwrap(),
            "aGVsbG8="
        );
    }

    #[test]
    fn damaged_service_body_is_skipped() {
        let key = [7; 32];
        let mut body = crypto::encrypt(&key, b"hello").unwrap();
        *body.last_mut().unwrap() ^= 1;
        assert!(encode_body(&key, "service", &body, None).is_none());
    }

    #[test]
    fn test_nack_disposition_default_when_omitted() {
        let msg: ClientMessage =
            serde_json::from_str(r#"{"type":"nack","message_id":"msg_x"}"#).unwrap();
        match msg {
            ClientMessage::Nack { disposition, .. } => {
                assert_eq!(disposition, NackDisposition::Requeue);
            }
            _ => panic!("expected Nack"),
        }
    }

    #[test]
    fn test_nack_disposition_dlq_parses() {
        let msg: ClientMessage =
            serde_json::from_str(r#"{"type":"nack","message_id":"msg_x","disposition":"dlq"}"#)
                .unwrap();
        match msg {
            ClientMessage::Nack { disposition, .. } => {
                assert_eq!(disposition, NackDisposition::Dlq);
            }
            _ => panic!("expected Nack"),
        }
    }

    #[test]
    fn test_nack_rejects_unknown_disposition() {
        assert!(serde_json::from_str::<ClientMessage>(
            r#"{"type":"nack","message_id":"msg_x","disposition":"foo"}"#,
        )
        .is_err());
    }
}

async fn send_json<T: Serialize>(socket: &mut WebSocket, msg: &T) -> Result<(), ()> {
    let text = serde_json::to_string(msg).map_err(|_| ())?;
    socket
        .send(WsMessage::Text(text.into()))
        .await
        .map_err(|_| ())
}

#[cfg(test)]
mod stream_tests {
    use super::*;
    use crate::config::Config;
    use serde_json::{json, Value};
    use tokio::io::{
        duplex, AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader, DuplexStream,
    };

    const API_KEY: &str = "hrl_sk_0123456789abcdef0123456789abcdef0123456789abcdef";
    const ACCOUNT: &str = "+{\"customer_id\":\"sample\",\"tier\":\"standard\"}\r\n";
    const MISSING: &str = "$-1\r\n"; // Redis GET after the entry is deleted.
    const ID: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

    // Exercise the real upgrade and stream loop without opening a network port.
    struct Listener(Option<DuplexStream>);

    impl axum::serve::Listener for Listener {
        type Io = DuplexStream;
        type Addr = ();

        async fn accept(&mut self) -> (Self::Io, ()) {
            match self.0.take() {
                Some(io) => (io, ()),
                None => std::future::pending().await,
            }
        }

        fn local_addr(&self) -> std::io::Result<()> {
            Ok(())
        }
    }

    struct Stream {
        client: BufReader<DuplexStream>,
    }

    impl Stream {
        async fn open(redis: redis::aio::MultiplexedConnection, capacity: usize) -> Self {
            let state = AppState {
                redis,
                config: Config {
                    redis_url: String::new(),
                    listen_addr: String::new(),
                    service_encryption_key: [7; 32],
                    register_secret: None,
                    stripe_api_key: None,
                    stripe_webhook_secret: None,
                    base_url: String::new(),
                },
            };
            let app = axum::Router::new()
                .route(
                    "/endpoints/{endpoint}/stream",
                    axum::routing::get(websocket_handler),
                )
                .with_state(state);
            let (client, server) = duplex(capacity);
            let listener = tokio::spawn(async move {
                axum::serve(Listener(Some(server)), app).await.unwrap();
            });
            let mut client = BufReader::new(client);
            client
                .write_all(
                    b"GET /endpoints/inbox/stream HTTP/1.1\r\nHost: example.test\r\n\
                Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\n\
                Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n",
                )
                .await
                .unwrap();
            let mut headers = String::new();
            while !headers.ends_with("\r\n\r\n") {
                assert_ne!(client.read_line(&mut headers).await.unwrap(), 0);
            }
            assert!(headers.starts_with("HTTP/1.1 101"));
            let mut stream = Self { client };
            stream
                .send(json!({"type": "auth", "api_key": API_KEY}))
                .await;
            assert_eq!(stream.frame().await, json!({"type": "auth_ok"}));
            listener.abort();
            stream
        }

        async fn send(&mut self, message: Value) {
            // Short masked client text frame with a zero mask.
            let text = message.to_string();
            assert!(text.len() < 126);
            let mut frame = vec![0x81, 0x80 | text.len() as u8, 0, 0, 0, 0];
            frame.extend_from_slice(text.as_bytes());
            self.client.write_all(&frame).await.unwrap();
        }

        async fn frame_len(&mut self) -> usize {
            assert_eq!(self.client.read_u8().await.unwrap(), 0x81);
            match self.client.read_u8().await.unwrap() {
                126 => self.client.read_u16().await.unwrap() as usize,
                127 => self.client.read_u64().await.unwrap() as usize,
                len => len as usize,
            }
        }

        async fn frame(&mut self) -> Value {
            let mut text = vec![0; self.frame_len().await];
            self.client.read_exact(&mut text).await.unwrap();
            serde_json::from_slice(&text).unwrap()
        }

        async fn expect_closed(&mut self) {
            assert_eq!(
                self.frame().await,
                json!({"type": "error", "reason": "API key is no longer valid"})
            );
            assert_eq!(self.client.read_u16().await.unwrap(), 0x8800); // Close
            assert_eq!(self.client.read(&mut [0]).await.unwrap(), 0);
        }
    }

    // Only simulate the transport for cases where the lookup stalls, the
    // connection breaks, or we need exact control over the response timing.
    async fn auth_peer(capacity: usize) -> (Stream, DuplexStream) {
        let (conn, mut peer) = duplex(4096);
        peer.write_all(b"+OK\r\n+OK\r\n").await.unwrap();
        let (redis, driver) =
            redis::aio::MultiplexedConnection::new(&redis::RedisConnectionInfo::default(), conn)
                .await
                .unwrap();
        let mut decoder = Default::default();
        for _ in 0..2 {
            redis::parse_redis_value_async(&mut decoder, &mut peer)
                .await
                .unwrap();
        }
        tokio::spawn(driver);
        let (stream, ()) = tokio::join!(Stream::open(redis, capacity), lookup(&mut peer, ACCOUNT));
        (stream, peer)
    }

    async fn expect_lookup(peer: &mut DuplexStream) {
        let expected = redis::cmd("GET")
            .arg(format!("apikey:{API_KEY}"))
            .get_packed_command();
        let mut request = vec![0; expected.len()];
        peer.read_exact(&mut request).await.unwrap();
        assert!(request == expected, "expected a single account lookup");
    }

    async fn lookup(peer: &mut DuplexStream, response: &str) {
        expect_lookup(peer).await;
        peer.write_all(response.as_bytes()).await.unwrap();
    }

    #[tokio::test(start_paused = true)]
    async fn keepalives_cannot_postpone_revocation() {
        timeout(POLL_INTERVAL * 2, async {
            let (mut stream, mut peer) = auth_peer(4096).await;
            for _ in 0..3 {
                sleep(POLL_INTERVAL / 4).await;
                // Masked, empty Ping. The WebSocket implementation replies with Pong.
                stream
                    .client
                    .write_all(&[0x89, 0x80, 0, 0, 0, 0])
                    .await
                    .unwrap();
                assert_eq!(stream.client.read_u16().await.unwrap(), 0x8a00);
                stream.send(json!({"type": "unknown"})).await;
            }
            timeout(POLL_INTERVAL / 2, lookup(&mut peer, MISSING))
                .await
                .unwrap();
            stream.expect_closed().await;
            assert_eq!(peer.read(&mut [0]).await.unwrap(), 0);
        })
        .await
        .unwrap();
    }

    #[tokio::test(start_paused = true)]
    async fn reassigned_key_cannot_change_the_stream_account() {
        timeout(POLL_INTERVAL * 5, async {
            let (mut stream, mut peer) = auth_peer(4096).await;
            lookup(
                &mut peer,
                "+{\"customer_id\":\"other\",\"tier\":\"standard\"}\r\n",
            )
            .await;
            stream.expect_closed().await;
            assert_eq!(peer.read(&mut [0]).await.unwrap(), 0);
        })
        .await
        .unwrap();
    }

    #[tokio::test(start_paused = true)]
    async fn a_late_success_after_timeout_cannot_authorize_the_next_poll() {
        timeout(AUTH_TIMEOUT + POLL_INTERVAL * 4, async {
            let (mut stream, mut peer) = auth_peer(4096).await;
            expect_lookup(&mut peer).await;
            sleep(AUTH_TIMEOUT + POLL_INTERVAL / 2).await;
            peer.write_all(ACCOUNT.as_bytes()).await.unwrap();
            lookup(&mut peer, MISSING).await;
            stream.expect_closed().await;
            assert_eq!(peer.read(&mut [0]).await.unwrap(), 0);
        })
        .await
        .expect("stream stalled after lookup timeout");
    }

    #[tokio::test(start_paused = true)]
    async fn broken_shared_connection_closes_without_revoking_the_key() {
        timeout(POLL_INTERVAL * 2, async {
            let (mut stream, mut peer) = auth_peer(4096).await;
            expect_lookup(&mut peer).await;
            drop(peer);
            assert_eq!(stream.client.read_u16().await.unwrap(), 0x8800);
            assert_eq!(stream.client.read(&mut [0]).await.unwrap(), 0);
        })
        .await
        .unwrap();
    }

    #[tokio::test(start_paused = true)]
    async fn full_buffer_still_checks_for_revocation_after_tryagain() {
        timeout(POLL_INTERVAL * 3, async {
            let (mut stream, mut peer) = auth_peer(4096).await;
            for n in 0..MAX_PENDING + 2 {
                stream
                    .send(json!({"type": "ack", "message_id": format!("msg_{n:064x}")}))
                    .await;
            }
            lookup(&mut peer, "-TRYAGAIN temporarily unavailable\r\n").await;
            tokio::select! {
                _ = stream.client.fill_buf() => panic!("unexpected WebSocket output"),
                _ = peer.read_u8() => panic!("unexpected Redis command"),
                _ = sleep(POLL_INTERVAL / 2) => {}
            }
            lookup(&mut peer, MISSING).await;
            stream.expect_closed().await;
            assert_eq!(peer.read(&mut [0]).await.unwrap(), 0);
        })
        .await
        .unwrap();
    }

    #[tokio::test(start_paused = true)]
    async fn pending_command_still_observes_close_and_eof() {
        for close in [true, false] {
            timeout(POLL_INTERVAL * 3, async {
                let (mut stream, mut peer) = auth_peer(4096).await;
                stream
                    .send(json!({"type": "ack", "message_id": format!("msg_{ID}")}))
                    .await;
                lookup(&mut peer, "-TRYAGAIN temporarily unavailable\r\n").await;
                tokio::select! {
                    _ = stream.client.fill_buf() => panic!("unexpected WebSocket output"),
                    _ = peer.read_u8() => panic!("unexpected Redis command"),
                    _ = sleep(POLL_INTERVAL / 2) => {}
                }
                if close {
                    stream
                        .client
                        .write_all(&[0x88, 0x80, 0, 0, 0, 0])
                        .await
                        .unwrap();
                } else {
                    // Disconnect during the next lookup, before a reply or timeout.
                    expect_lookup(&mut peer).await;
                    stream.client.shutdown().await.unwrap();
                }
                let mut tail = Vec::new();
                timeout(POLL_INTERVAL / 4, stream.client.read_to_end(&mut tail))
                    .await
                    .unwrap()
                    .unwrap();
                assert!(tail.is_empty() || tail == [0x88, 0]);
            })
            .await
            .unwrap();
        }
    }

    #[tokio::test(start_paused = true)]
    async fn stalled_error_or_close_write_drops_the_stream() {
        let error_len = 2 + serde_json::to_string(&ServerMessage::Error {
            reason: "API key is no longer valid".into(),
        })
        .unwrap()
        .len();
        for capacity in [error_len - 1, error_len] {
            timeout(POLL_INTERVAL * 2 + CLOSE_TIMEOUT, async {
                let (mut stream, mut peer) = auth_peer(capacity).await;
                lookup(&mut peer, MISSING).await;
                // Do not drain any output until the handler has dropped its connection.
                assert_eq!(peer.read(&mut [0]).await.unwrap(), 0);
                let mut bytes = Vec::new();
                stream.client.read_to_end(&mut bytes).await.unwrap();
                assert_eq!(bytes.len(), capacity);
            })
            .await
            .unwrap();
        }
    }

    mod redis_integration {
        use super::*;
        use crate::config::Tier;
        use redis::aio::MultiplexedConnection;
        use std::path::PathBuf;
        use std::process::{Child, Command, Stdio};

        // Never connect to a configured or shared database. Each test gets
        // a private Redis with no TCP listener and no files to persist.
        struct RedisServer {
            child: Child,
            path: PathBuf,
        }

        impl Drop for RedisServer {
            fn drop(&mut self) {
                let _ = self.child.kill();
                let _ = self.child.wait();
                let _ = std::fs::remove_file(&self.path);
            }
        }

        impl RedisServer {
            async fn start() -> (Self, MultiplexedConnection) {
                let path =
                    std::env::temp_dir().join(format!("herald-{}.sock", uuid::Uuid::new_v4()));
                let child = Command::new("redis-server")
                    .args([
                        "--port",
                        "0",
                        "--save",
                        "",
                        "--appendonly",
                        "no",
                        "--unixsocket",
                    ])
                    .arg(&path)
                    .stdout(Stdio::null())
                    .spawn()
                    .expect("redis-server is required for stream integration tests");
                let mut server = Self { child, path };
                let client =
                    redis::Client::open(format!("redis+unix://{}", server.path.display())).unwrap();
                let conn = timeout(AUTH_TIMEOUT, async {
                    loop {
                        if let Ok(conn) = client.get_multiplexed_async_connection().await {
                            break conn;
                        }
                        assert!(
                            server.child.try_wait().unwrap().is_none(),
                            "Redis exited on startup"
                        );
                        sleep(Duration::from_millis(10)).await;
                    }
                })
                .await
                .expect("test Redis failed to start");
                (server, conn)
            }
        }

        struct Fixture {
            _server: RedisServer,
            conn: MultiplexedConnection,
            stream: Stream,
        }

        // Advance only the handler's clock. Redis uses its own real clock.
        async fn advance_stream(seconds: u64) {
            tokio::time::pause();
            tokio::time::advance(Duration::from_secs(seconds)).await;
            tokio::time::resume();
        }

        impl Fixture {
            async fn open() -> Self {
                let (server, mut conn) = RedisServer::start().await;
                auth::register_account(&mut conn, API_KEY, "sample", Tier::Standard, 0)
                    .await
                    .unwrap();
                let stream = timeout(AUTH_TIMEOUT, Stream::open(conn.clone(), 4096))
                    .await
                    .unwrap();
                Self {
                    _server: server,
                    conn,
                    stream,
                }
            }

            async fn enqueue(&mut self) {
                self.enqueue_message(ID, b"hello").await;
            }

            async fn enqueue_message(&mut self, id: &str, body: &[u8]) {
                let message = queue::Message {
                    message_id: id.into(),
                    endpoint: "inbox".into(),
                    fingerprint: crypto::fingerprint(body),
                    body: body.to_vec(),
                    encryption: "none".into(),
                    headers: None,
                    key_version: None,
                    received_at: 0,
                    deliver_count: 0,
                };
                assert!(queue::enqueue(&mut self.conn, "sample", &message, 3600)
                    .await
                    .unwrap());
            }

            async fn expect_delivery(&mut self) {
                assert_eq!(
                    timeout(POLL_INTERVAL * 3, self.stream.frame())
                        .await
                        .unwrap(),
                    json!({
                        "type": "message", "message_id": format!("msg_{ID}"),
                        "body": "aGVsbG8=", "deliver_count": 1, "received_at": 0
                    })
                );
                self.assert_inflight(1).await;
                assert!((295..=300).contains(&self.ttl().await));
            }

            async fn expect_ack(&mut self) {
                assert_eq!(
                    timeout(POLL_INTERVAL, self.stream.frame()).await.unwrap(),
                    json!({"type": "ack_ok", "message_id": format!("msg_{ID}")})
                );
                let inflight: usize = self.conn.llen("inflight:sample:inbox").await.unwrap();
                let metadata: bool = self.conn.exists(format!("meta:{ID}")).await.unwrap();
                assert_eq!(inflight, 0);
                assert_eq!(self.ttl().await, -2);
                assert!(!metadata);
            }

            async fn assert_inflight(&mut self, count: u32) {
                assert_eq!(
                    queue::depth(&mut self.conn, "sample", "inbox")
                        .await
                        .unwrap(),
                    0
                );
                let ids: Vec<String> = self
                    .conn
                    .lrange("inflight:sample:inbox", 0, -1)
                    .await
                    .unwrap();
                assert_eq!(ids, [ID]);
                let deliveries: u32 = self
                    .conn
                    .hget(format!("meta:{ID}"), "deliver_count")
                    .await
                    .unwrap();
                assert_eq!(deliveries, count);
                assert!(self.ttl().await > 0);
            }

            async fn ttl(&mut self) -> i64 {
                self.conn.ttl(format!("visibility:{ID}")).await.unwrap()
            }

            async fn revoke(&mut self) {
                assert_eq!(
                    self.conn
                        .del::<_, usize>(format!("apikey:{API_KEY}"))
                        .await
                        .unwrap(),
                    1
                );
            }

            async fn send(&mut self, action: &str) {
                self.stream
                    .send(json!({"type": action, "message_id": format!("msg_{ID}")}))
                    .await;
            }

            // Count real commands without issuing a GET of our own.
            async fn calls(&mut self, command: &str) -> usize {
                let info: String = redis::cmd("INFO")
                    .arg("commandstats")
                    .query_async(&mut self.conn)
                    .await
                    .unwrap();
                let prefix = format!("cmdstat_{command}:calls=");
                info.lines()
                    .find_map(|line| line.strip_prefix(&prefix))
                    .map(|s| s.split(',').next().unwrap().parse().unwrap())
                    .unwrap_or(0)
            }

            async fn wait_for(&mut self, command: &str, n: usize) {
                timeout(POLL_INTERVAL * 2, async {
                    while self.calls(command).await < n {
                        sleep(Duration::from_millis(10)).await;
                    }
                })
                .await
                .expect("command never reached Redis");
            }

            async fn fail_lookups(&mut self) {
                // Force GET to return a Redis error until the account is restored.
                let key = format!("apikey:{API_KEY}");
                let _: () = redis::pipe()
                    .atomic()
                    .del(&key)
                    .ignore()
                    .lpush(&key, "unavailable")
                    .ignore()
                    .query_async(&mut self.conn)
                    .await
                    .unwrap();
            }

            async fn recover(&mut self, lookups: usize) {
                self.wait_for("get", lookups).await;
                assert!(timeout(POLL_INTERVAL / 2, self.stream.client.fill_buf())
                    .await
                    .is_err());
                assert_eq!(self.calls("get").await, lookups);
                auth::register_account(&mut self.conn, API_KEY, "sample", Tier::Standard, 0)
                    .await
                    .unwrap();
            }
        }

        #[tokio::test]
        async fn removed_key_closes_before_popping_the_queue() {
            let mut f = Fixture::open().await;
            f.revoke().await;
            f.enqueue().await;
            assert!(timeout(POLL_INTERVAL / 2, f.stream.client.fill_buf())
                .await
                .is_err());
            assert_eq!(f.calls("get").await, 1);
            timeout(POLL_INTERVAL, f.stream.expect_closed())
                .await
                .unwrap();
            assert_eq!(f.calls("get").await, 2);
            assert_eq!(f.calls("rpoplpush").await, 0);
            let queued: Vec<String> = f.conn.lrange("queue:sample:inbox", 0, -1).await.unwrap();
            assert_eq!(queued, [ID]);
            assert_eq!(
                f.conn
                    .llen::<_, usize>("inflight:sample:inbox")
                    .await
                    .unwrap(),
                0
            );
            assert_eq!(f.ttl().await, -2);
            assert_eq!(
                f.conn
                    .hget::<_, _, u32>(format!("meta:{ID}"), "deliver_count")
                    .await
                    .unwrap(),
                0
            );
        }

        #[tokio::test]
        async fn removed_key_cannot_ack_nack_or_extend_a_delivery() {
            for action in ["ack", "nack", "heartbeat"] {
                let mut f = Fixture::open().await;
                f.enqueue().await;
                f.expect_delivery().await;
                f.revoke().await;
                // A successful heartbeat would reset this to 300 seconds.
                assert!(queue::heartbeat(&mut f.conn, ID, 30).await.unwrap());
                f.send(action).await;
                timeout(POLL_INTERVAL / 2, f.stream.expect_closed())
                    .await
                    .expect("command must trigger its own check");
                assert_eq!(f.calls("get").await, 3);
                f.assert_inflight(1).await;
                assert!(f.ttl().await <= 30);
            }
        }

        #[tokio::test]
        async fn healthy_stream_drains_a_burst_of_commands_in_order() {
            let mut f = Fixture::open().await;
            f.enqueue().await;
            f.expect_delivery().await;
            for _ in 0..=MAX_PENDING {
                f.send("heartbeat").await;
            }
            f.send("ack").await;
            f.expect_ack().await;
            assert_eq!(f.calls("get").await, MAX_PENDING + 4);
            assert_eq!(f.calls("expire").await, MAX_PENDING + 2);
        }

        #[tokio::test]
        async fn slow_reader_receives_the_entire_delivery() {
            let mut f = Fixture::open().await;
            let body = vec![b'x'; Tier::Standard.limits().max_payload_bytes];
            f.enqueue_message(ID, &body).await;
            let len = timeout(POLL_INTERVAL * 3, f.stream.frame_len())
                .await
                .unwrap();
            let mut frame = vec![0; len];
            // A 1 MiB body takes over six seconds at 4 KiB per 20 ms after Base64.
            tokio::time::pause();
            for chunk in frame.chunks_mut(4096) {
                timeout(POLL_INTERVAL, f.stream.client.read_exact(chunk))
                    .await
                    .unwrap()
                    .unwrap();
                tokio::time::advance(Duration::from_millis(20)).await;
            }
            tokio::time::resume();
            let delivery: Value = serde_json::from_slice(&frame).unwrap();
            assert_eq!(delivery["message_id"], format!("msg_{ID}"));
            assert!(delivery["body"] == base64::engine::general_purpose::STANDARD.encode(body));
            f.send("ack").await;
            f.expect_ack().await;
        }

        #[tokio::test]
        async fn nack_before_close_reaches_the_dead_letter_queue() {
            for (retry, heartbeat_first) in
                [(false, false), (true, false), (false, true), (true, true)]
            {
                let mut f = Fixture::open().await;
                f.enqueue().await;
                advance_stream(2).await;
                f.expect_delivery().await;
                if retry {
                    f.fail_lookups().await;
                }
                if heartbeat_first {
                    // The NACK will be buffered behind another command when Close arrives.
                    f.send("heartbeat").await;
                }
                f.stream
                    .send(json!({
                        "type": "nack", "message_id": format!("msg_{ID}"), "disposition": "dlq"
                    }))
                    .await;
                if retry {
                    f.recover(3).await;
                    advance_stream(2).await;
                }
                // Queue Close before the handler can finish the successful account GET.
                f.stream
                    .client
                    .write_all(&[0x88, 0x80, 0, 0, 0, 0])
                    .await
                    .unwrap();
                timeout(POLL_INTERVAL, f.stream.client.read_to_end(&mut Vec::new()))
                    .await
                    .unwrap()
                    .unwrap();
                let dead: Vec<String> = f.conn.lrange("dead:sample:inbox", 0, -1).await.unwrap();
                assert_eq!(
                    dead,
                    [ID],
                    "retry = {retry}, heartbeat_first = {heartbeat_first}"
                );
                assert_eq!(f.ttl().await, -2);
                assert_eq!(f.calls("expire").await, 1 + usize::from(heartbeat_first));
                assert_eq!(
                    f.calls("get").await,
                    3 + usize::from(retry) + usize::from(heartbeat_first)
                );
            }
        }

        #[tokio::test]
        async fn redis_error_preserves_an_ack_burst_larger_than_the_buffer() {
            let mut f = Fixture::open().await;
            let mut ids = Vec::new();
            for n in 0..MAX_PENDING + 2 {
                let body = n.to_be_bytes();
                let id = crypto::message_id("inbox", 0, &body);
                f.enqueue_message(&id, &body).await;
                advance_stream(2).await;
                let delivery = timeout(POLL_INTERVAL, f.stream.frame()).await.unwrap();
                let wire_id = crypto::wire_message_id(&id);
                assert_eq!(delivery["message_id"], wire_id);
                ids.push(wire_id);
            }

            f.fail_lookups().await;
            for id in &ids {
                f.stream
                    .send(json!({"type": "ack", "message_id": id}))
                    .await;
            }
            f.recover(1 + ids.len() + 1).await; // Auth, one GET per delivery, one failure.
            assert_eq!(f.calls("lrem").await, 0);
            for id in ids {
                assert_eq!(
                    timeout(POLL_INTERVAL, f.stream.frame()).await.unwrap(),
                    json!({"type": "ack_ok", "message_id": id})
                );
            }
            assert_eq!(
                f.conn
                    .llen::<_, usize>("inflight:sample:inbox")
                    .await
                    .unwrap(),
                0
            );
        }

        #[tokio::test]
        async fn redis_error_defers_delivery_until_a_successful_check() {
            let mut f = Fixture::open().await;
            f.fail_lookups().await;
            f.enqueue().await;
            f.recover(2).await;
            assert_eq!(
                queue::depth(&mut f.conn, "sample", "inbox").await.unwrap(),
                1
            );
            assert_eq!(f.calls("rpoplpush").await, 0);
            f.expect_delivery().await;
            assert_eq!(f.calls("get").await, 3);
        }

        #[tokio::test]
        async fn redis_error_defers_ack_until_a_successful_check() {
            let mut f = Fixture::open().await;
            f.enqueue().await;
            f.expect_delivery().await;
            f.fail_lookups().await;
            f.send("ack").await;
            f.recover(3).await;
            f.assert_inflight(1).await;
            f.expect_ack().await;
        }

        #[tokio::test]
        async fn revocation_during_a_failed_check_cancels_the_pending_ack() {
            let mut f = Fixture::open().await;
            f.enqueue().await;
            f.expect_delivery().await;
            f.fail_lookups().await;
            f.send("ack").await;
            f.wait_for("get", 3).await;
            f.revoke().await;
            timeout(POLL_INTERVAL * 2, f.stream.expect_closed())
                .await
                .unwrap();
            assert_eq!(f.calls("get").await, 4);
            assert_eq!(f.calls("lrem").await, 0);
            f.assert_inflight(1).await;
        }

        #[tokio::test]
        async fn successful_heartbeat_extends_the_deadline_for_a_later_retry() {
            let mut f = Fixture::open().await;
            f.enqueue().await;
            f.expect_delivery().await;
            advance_stream(250).await;
            f.wait_for("rpoplpush", 2).await;
            f.send("heartbeat").await;
            f.wait_for("expire", 2).await; // Metadata at enqueue, then visibility.
            advance_stream(51).await;
            f.wait_for("rpoplpush", 3).await;
            f.fail_lookups().await;
            f.send("ack").await;
            f.recover(6).await;
            f.assert_inflight(1).await;
            f.expect_ack().await;
        }

        #[tokio::test]
        async fn delayed_commands_cannot_affect_a_new_lease_for_the_same_id() {
            let mut f = Fixture::open().await;
            f.enqueue().await;
            f.expect_delivery().await;
            // Most of the original lease has already elapsed when the outage starts.
            advance_stream(250).await;
            f.wait_for("rpoplpush", 2).await;

            f.fail_lookups().await;
            for action in ["ack", "nack", "heartbeat"] {
                f.send(action).await;
            }
            f.wait_for("get", 4).await;
            // Expire and reap in Redis, then let a different consumer fetch the ID.
            let _: () = f.conn.del(format!("visibility:{ID}")).await.unwrap();
            assert_eq!(queue::reap_expired(&mut f.conn, 3).await.unwrap(), 1);
            let messages = queue::fetch(&mut f.conn, "sample", "inbox", 1, 60)
                .await
                .unwrap();
            assert_eq!(messages[0].deliver_count, 2);
            advance_stream(51).await;
            f.recover(5).await;
            for _ in 0..3 {
                assert_eq!(
                    timeout(POLL_INTERVAL * 2, f.stream.frame()).await.unwrap(),
                    json!({"type": "error", "reason": format!("message msg_{ID} not in flight")})
                );
            }
            f.assert_inflight(2).await;
            assert!(f.ttl().await <= 60);
        }
    }
}
