use std::time::Duration;

use axum::extract::ws::{Message as WsMessage, WebSocket, WebSocketUpgrade};
use axum::extract::{Path, State};
use axum::response::IntoResponse;
use base64::Engine as _;
use redis::AsyncCommands;
use serde::{Deserialize, Serialize};
use tokio::time::timeout;

use crate::auth;
use crate::crypto;
use crate::error::HeraldError;
use crate::queue;
use crate::state::AppState;

const AUTH_TIMEOUT: Duration = Duration::from_secs(5);
const POLL_INTERVAL: Duration = Duration::from_secs(1);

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
    // Keep at most one command while Redis is unavailable. Retry it on a poll
    // tick before reading another command or fetching a new delivery.
    let mut pending = None;
    loop {
        tokio::select! {
            frame = socket.recv(), if pending.is_none() => match frame {
                Some(Ok(WsMessage::Text(text))) => {
                    let Ok(msg) = serde_json::from_str::<ClientMessage>(&text) else {
                        continue;
                    };
                    pending = Some(msg);
                }
                Some(Ok(WsMessage::Close(_))) | None => {
                    tracing::info!(customer_id = %account.customer_id, "WebSocket disconnected");
                    return;
                }
                _ => continue,
            },
            _ = tokio::time::sleep(POLL_INTERVAL) => {}
        }

        // Check after waiting, before either a command or fetch can change the queue.
        let check = stream_key_valid(&mut conn, &account, &state.config.redis_url);
        let Ok(Ok(valid)) = timeout(AUTH_TIMEOUT, check).await else {
            // Wait for a definite answer from Redis.
            continue;
        };
        if !valid {
            let msg = ServerMessage::Error {
                reason: "API key is no longer valid".into(),
            };
            let _ = send_json(&mut socket, &msg).await;
            let _ = socket.send(WsMessage::Close(None)).await;
            return;
        }

        if let Some(msg) = pending.take() {
            handle_client_message(&mut conn, &mut socket, &account, &endpoint_name, msg).await;
            continue;
        }

        let messages =
            match queue::fetch(&mut conn, &account.customer_id, &endpoint_name, 1, 300).await {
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
        }
    }
}

/// A stream stays bound to the account that opened it.
async fn stream_key_valid(
    conn: &mut redis::aio::MultiplexedConnection,
    account: &auth::Account,
    redis_url: &str,
) -> Result<bool, HeraldError> {
    match auth::lookup_account(conn, &account.api_key).await {
        Ok(current) => Ok(current.customer_id == account.customer_id),
        Err(HeraldError::Unauthorized(_)) => Ok(false),
        Err(HeraldError::Redis(err)) if err.is_unrecoverable_error() => {
            // Clones share a broken connection. Replace it for the next pass,
            // leaving this pass without authorization to touch the queue.
            *conn = redis::Client::open(redis_url)?
                .get_multiplexed_async_connection()
                .await?;
            Err(err.into())
        }
        Err(err) => Err(err),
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
    socket: &mut WebSocket,
    account: &auth::Account,
    endpoint_name: &str,
    msg: ClientMessage,
) {
    match msg {
        ClientMessage::Ack { message_id } => {
            let raw_id = match crypto::parse_wire_message_id(&message_id) {
                Ok(r) => r,
                Err(e) => {
                    let _ = send_json(
                        socket,
                        &ServerMessage::Error {
                            reason: e.to_string(),
                        },
                    )
                    .await;
                    return;
                }
            };
            match queue::ack(conn, &account.customer_id, endpoint_name, &raw_id).await {
                Ok(true) => {
                    let _ = send_json(socket, &ServerMessage::AckOk { message_id }).await;
                }
                Ok(false) => {
                    let _ = send_json(
                        socket,
                        &ServerMessage::Error {
                            reason: format!("message {message_id} not in flight"),
                        },
                    )
                    .await;
                }
                Err(e) => {
                    let _ = send_json(
                        socket,
                        &ServerMessage::Error {
                            reason: e.to_string(),
                        },
                    )
                    .await;
                }
            }
        }
        ClientMessage::Nack {
            message_id,
            disposition,
        } => {
            let raw_id = match crypto::parse_wire_message_id(&message_id) {
                Ok(r) => r,
                Err(e) => {
                    let _ = send_json(
                        socket,
                        &ServerMessage::Error {
                            reason: e.to_string(),
                        },
                    )
                    .await;
                    return;
                }
            };
            let permanent = disposition == NackDisposition::Dlq;
            let _ = queue::nack(
                conn,
                &account.customer_id,
                endpoint_name,
                &raw_id,
                permanent,
                3,
            )
            .await;
        }
        ClientMessage::Heartbeat { message_id } => {
            let raw_id = match crypto::parse_wire_message_id(&message_id) {
                Ok(r) => r,
                Err(e) => {
                    let _ = send_json(
                        socket,
                        &ServerMessage::Error {
                            reason: e.to_string(),
                        },
                    )
                    .await;
                    return;
                }
            };
            let _ = queue::heartbeat(conn, &raw_id, 300).await;
        }
        ClientMessage::Auth { .. } => {
            let _ = send_json(
                socket,
                &ServerMessage::Error {
                    reason: "already authenticated".into(),
                },
            )
            .await;
        }
    }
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
        redis: DuplexStream,
    }

    impl Stream {
        async fn open() -> Self {
            let (conn, mut peer) = duplex(4096);
            // Reply to the Redis driver's two CLIENT SETINFO commands.
            peer.write_all(b"+OK\r\n+OK\r\n").await.unwrap();
            let (redis, driver) = redis::aio::MultiplexedConnection::new(
                &redis::RedisConnectionInfo::default(),
                conn,
            )
            .await
            .unwrap();
            let mut decoder = Default::default();
            for _ in 0..2 {
                redis::parse_redis_value_async(&mut decoder, &mut peer)
                    .await
                    .unwrap();
            }
            tokio::spawn(driver);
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
            let (client, server) = duplex(4096);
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
            let mut stream = Self {
                client,
                redis: peer,
            };
            stream
                .send(json!({"type": "auth", "api_key": API_KEY}))
                .await;
            stream.lookup(ACCOUNT).await;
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

        async fn frame(&mut self) -> Value {
            assert_eq!(self.client.read_u8().await.unwrap(), 0x81);
            let len = match self.client.read_u8().await.unwrap() {
                126 => self.client.read_u16().await.unwrap() as usize,
                len => len as usize,
            };
            let mut text = vec![0; len];
            self.client.read_exact(&mut text).await.unwrap();
            serde_json::from_slice(&text).unwrap()
        }

        // Check the entire command before answering. A premature fetch, mutation
        // or second lookup in the same poll must fail the test.
        async fn expect_command(&mut self, args: &[&str]) {
            let expected = redis::cmd(args[0]).arg(&args[1..]).get_packed_command();
            let mut request = vec![0; expected.len()];
            self.redis.read_exact(&mut request).await.unwrap();
            assert!(request == expected, "expected Redis {}", args[0]);
        }

        async fn reply(&mut self, args: &[&str], response: &str) {
            self.expect_command(args).await;
            self.redis.write_all(response.as_bytes()).await.unwrap();
        }

        async fn lookup(&mut self, response: &str) {
            self.reply(&["GET", &format!("apikey:{API_KEY}")], response)
                .await;
        }

        async fn expect_idle(&mut self) {
            tokio::select! {
                _ = self.client.fill_buf() => panic!("unexpected WebSocket output"),
                _ = self.redis.read_u8() => panic!("unexpected Redis command"),
                _ = tokio::time::sleep(POLL_INTERVAL / 2) => {}
            }
        }

        async fn expect_closed(mut self) {
            assert_eq!(
                self.frame().await,
                json!({"type": "error", "reason": "API key is no longer valid"})
            );
            assert_eq!(self.client.read_u16().await.unwrap(), 0x8800); // Close
            assert_eq!(self.client.read(&mut [0]).await.unwrap(), 0);
            assert_eq!(self.redis.read(&mut [0]).await.unwrap(), 0);
        }

        async fn deliver(&mut self) {
            self.lookup(ACCOUNT).await;
            self.reply(
                &["RPOPLPUSH", "queue:sample:inbox", "inflight:sample:inbox"],
                &format!("+{ID}\r\n"),
            )
            .await;
            let meta = format!("meta:{ID}");
            self.reply(
                &["SETEX", &format!("visibility:{ID}"), "300", "1"],
                "+OK\r\n",
            )
            .await;
            self.reply(&["HINCRBY", &meta, "deliver_count", "1"], ":1\r\n")
                .await;
            self.reply(
                &["HGETALL", &meta],
                &format!(
                    "*8\r\n+body\r\n+aGVsbG8=\r\n+encryption\r\n+none\r\n\
                    +fingerprint\r\n+{}\r\n+deliver_count\r\n+1\r\n",
                    crypto::fingerprint(b"hello")
                ),
            )
            .await;
            assert_eq!(
                self.frame().await,
                json!({
                    "type": "message", "message_id": format!("msg_{ID}"),
                    "body": "aGVsbG8=", "deliver_count": 1, "received_at": 0
                })
            );
        }
    }

    // Bound both sides of the exchange if the handler stops making progress.
    async fn with_stream(check: impl AsyncFnOnce(Stream)) {
        timeout(POLL_INTERVAL * 5, async {
            check(Stream::open().await).await;
        })
        .await
        .expect("stream stalled");
    }

    #[tokio::test(start_paused = true)]
    async fn removed_key_closes_before_popping_the_queue() {
        with_stream(async |mut stream| {
            // A check made before waiting would miss a key removed while idle.
            stream.expect_idle().await;
            stream.lookup(MISSING).await;
            stream.expect_closed().await;
        })
        .await;
    }

    #[tokio::test(start_paused = true)]
    async fn reassigned_key_cannot_change_the_stream_account() {
        with_stream(async |mut stream| {
            stream
                .lookup("+{\"customer_id\":\"other\",\"tier\":\"standard\"}\r\n")
                .await;
            stream.expect_closed().await;
        })
        .await;
    }

    #[tokio::test(start_paused = true)]
    async fn removed_key_cannot_ack_nack_or_extend_a_delivery() {
        for action in ["ack", "nack", "heartbeat"] {
            with_stream(async |mut stream| {
                stream.deliver().await;
                stream
                    .send(json!({"type": action, "message_id": format!("msg_{ID}")}))
                    .await;
                timeout(POLL_INTERVAL / 2, stream.lookup(MISSING))
                    .await
                    .expect("command must trigger its own check");
                stream.expect_closed().await;
            })
            .await;
        }
    }

    #[tokio::test(start_paused = true)]
    async fn redis_error_defers_delivery_until_a_successful_check() {
        with_stream(async |mut stream| {
            stream.lookup("-TRYAGAIN temporarily unavailable\r\n").await;
            stream.expect_idle().await;
            stream.deliver().await;
        })
        .await;
    }

    #[tokio::test(start_paused = true)]
    async fn redis_error_defers_ack_until_a_successful_check() {
        with_stream(async |mut stream| {
            stream.deliver().await;
            let message_id = format!("msg_{ID}");
            stream
                .send(json!({"type": "ack", "message_id": message_id}))
                .await;
            stream.lookup("-TRYAGAIN temporarily unavailable\r\n").await;
            stream.expect_idle().await;
            stream.lookup(ACCOUNT).await;
            stream
                .reply(&["LREM", "inflight:sample:inbox", "1", ID], ":1\r\n")
                .await;
            stream
                .reply(&["DEL", &format!("visibility:{ID}")], ":1\r\n")
                .await;
            stream
                .reply(&["DEL", &format!("meta:{ID}")], ":1\r\n")
                .await;
            assert_eq!(
                stream.frame().await,
                json!({"type": "ack_ok", "message_id": message_id})
            );
        })
        .await;
    }

    #[tokio::test(start_paused = true)]
    async fn a_late_success_after_timeout_cannot_authorize_the_next_poll() {
        timeout(AUTH_TIMEOUT + POLL_INTERVAL * 4, async {
            let mut stream = Stream::open().await;
            stream
                .expect_command(&["GET", &format!("apikey:{API_KEY}")])
                .await;
            tokio::time::sleep(AUTH_TIMEOUT + POLL_INTERVAL / 2).await;
            stream.redis.write_all(ACCOUNT.as_bytes()).await.unwrap();
            stream.lookup(MISSING).await;
            stream.expect_closed().await;
        })
        .await
        .expect("stream stalled after lookup timeout");
    }
}
