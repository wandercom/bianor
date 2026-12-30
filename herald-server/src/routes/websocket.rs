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

    // Main message loop: poll queue and push to client
    let mut conn = state.redis.clone();
    loop {
        tokio::select! {
            client_msg = socket.recv() => {
                match client_msg {
                    Some(Ok(WsMessage::Text(text))) => {
                        if let Ok(msg) = serde_json::from_str::<ClientMessage>(&text) {
                            handle_client_message(
                                &mut conn, &mut socket, &account, &endpoint_name, msg,
                            ).await;
                        }
                    }
                    Some(Ok(WsMessage::Close(_))) | None => {
                        tracing::info!(customer_id = %account.customer_id, "WebSocket disconnected");
                        break;
                    }
                    _ => {}
                }
            }
            _ = tokio::time::sleep(POLL_INTERVAL) => {
                let messages = match queue::fetch(
                    &mut conn, &account.customer_id, &endpoint_name, 1, 300,
                ).await {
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
                        &state.config.service_encryption_key, &msg, stored_body.as_deref(),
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
