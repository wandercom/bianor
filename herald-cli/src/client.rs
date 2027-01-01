use serde::de::{value::MapAccessDeserializer, MapAccess, Visitor};
use serde::{Deserialize, Deserializer, Serialize};

use crate::error::CliError;

/// Herald API client for polling, ACK, and NACK operations.
pub struct HeraldClient {
    base_url: String,
    api_key: String,
    http: reqwest::Client,
}

/// A poll result with an explicit `data` array, even when the queue is empty.
#[derive(Debug)]
pub struct PollResponse {
    pub data: Vec<QueueMessage>,
    pub has_more: bool,
    pub queue_depth: u64,
}

impl<'de> Deserialize<'de> for PollResponse {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct ListVisitor;

        impl<'de> Visitor<'de> for ListVisitor {
            type Value = PollResponse;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a list object with a data field")
            }

            fn visit_map<A: MapAccess<'de>>(self, map: A) -> Result<PollResponse, A::Error> {
                // Derived structs also accept positional arrays. Use the derived
                // field checks only once we know the response is an object.
                #[derive(Deserialize)]
                #[serde(remote = "PollResponse")]
                struct Fields {
                    data: Vec<QueueMessage>,
                    #[serde(default)]
                    has_more: bool,
                    #[serde(default)]
                    queue_depth: u64,
                }

                Fields::deserialize(MapAccessDeserializer::new(map))
            }
        }

        deserializer.deserialize_map(ListVisitor)
    }
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct QueueMessage {
    /// Wire-format message id (e.g. `msg_<hex>`). Treat as opaque.
    pub message_id: String,
    /// Wire-format fingerprint (e.g. `fp_<hex>`). Treat as opaque.
    pub fingerprint: String,
    pub body: String,
    pub headers: Option<serde_json::Value>,
    /// Unix integer seconds since epoch.
    pub received_at: i64,
    pub deliver_count: u32,
    pub encryption: String,
    pub key_version: Option<String>,
}

#[derive(Debug, Serialize)]
struct BatchAckRequest {
    message_ids: Vec<String>,
}

#[derive(Debug, Serialize)]
struct NackBody {
    disposition: &'static str,
}

#[derive(Deserialize)]
#[serde(tag = "object", rename_all = "snake_case", deny_unknown_fields)]
enum Confirmation {
    AckResult {
        message_id: String,
        acknowledged: bool,
    },
    NackResult {
        message_id: String,
        disposition: String,
    },
}

const MAX_CONFIRMATION_BYTES: usize = 4096;

async fn read_confirmation(
    mut resp: reqwest::Response,
    operation: &str,
) -> Result<Confirmation, CliError> {
    let status = resp.status();
    let mut body = Vec::new();
    while let Some(chunk) = resp
        .chunk()
        .await
        .map_err(|e| CliError::Http(format!("{operation} response: {e}")))?
    {
        if chunk.len() > MAX_CONFIRMATION_BYTES - body.len() {
            return Err(CliError::Http(format!("{operation} response too large")));
        }
        body.extend_from_slice(&chunk);
    }
    if !status.is_success() {
        return Err(CliError::Http(format!(
            "{operation} failed: {}",
            String::from_utf8_lossy(&body)
        )));
    }
    serde_json::from_slice(&body)
        .map_err(|e| CliError::Http(format!("invalid {operation} confirmation: {e}")))
}

impl HeraldClient {
    pub fn new(base_url: &str, api_key: &str) -> Self {
        // Poll and acknowledge at the same configured endpoint without replaying requests.
        let http = reqwest::Client::builder()
            .timeout(std::time::Duration::from_secs(30))
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .build()
            .expect("failed to build HTTP client");

        Self {
            base_url: base_url.trim_end_matches('/').to_string(),
            api_key: api_key.to_string(),
            http,
        }
    }

    /// Poll for messages from an endpoint.
    pub async fn poll(
        &self,
        endpoint: &str,
        limit: usize,
        visibility_timeout: u64,
    ) -> Result<Vec<QueueMessage>, CliError> {
        let url = format!(
            "{}/endpoints/{}/messages?limit={}&visibility_timeout={}",
            self.base_url, endpoint, limit, visibility_timeout
        );

        let resp = self
            .http
            .get(&url)
            .header("Authorization", format!("Bearer {}", self.api_key))
            .send()
            .await
            .map_err(|e| CliError::Http(e.to_string()))?;

        if !resp.status().is_success() {
            let status = resp.status();
            let body = resp.text().await.unwrap_or_default();
            return Err(CliError::Http(format!("{status}: {body}")));
        }

        let poll_resp: PollResponse = resp
            .json()
            .await
            .map_err(|e| CliError::Http(e.to_string()))?;

        Ok(poll_resp.data)
    }

    /// Acknowledge a processed message. `message_id` should be the wire-format
    /// id returned by `poll` (e.g. `msg_<hex>`).
    pub async fn ack(&self, endpoint: &str, message_id: &str) -> Result<(), CliError> {
        let url = format!(
            "{}/endpoints/{}/messages/{}/ack",
            self.base_url, endpoint, message_id
        );

        let resp = self
            .http
            .post(&url)
            .header("Authorization", format!("Bearer {}", self.api_key))
            .send()
            .await
            .map_err(|e| CliError::Http(e.to_string()))?;

        match read_confirmation(resp, "ack").await? {
            Confirmation::AckResult {
                message_id: id,
                acknowledged: true,
            } if id == message_id => Ok(()),
            _ => Err(CliError::Http(format!(
                "ack not confirmed for {message_id}"
            ))),
        }
    }

    /// Negative-acknowledge a message. `permanent: true` routes to the DLQ;
    /// `false` requeues for another attempt.
    pub async fn nack(
        &self,
        endpoint: &str,
        message_id: &str,
        permanent: bool,
    ) -> Result<(), CliError> {
        let url = format!(
            "{}/endpoints/{}/messages/{}/nack",
            self.base_url, endpoint, message_id
        );

        let body = NackBody {
            disposition: if permanent { "dlq" } else { "requeue" },
        };

        let resp = self
            .http
            .post(&url)
            .header("Authorization", format!("Bearer {}", self.api_key))
            .json(&body)
            .send()
            .await
            .map_err(|e| CliError::Http(e.to_string()))?;

        match read_confirmation(resp, "nack").await? {
            Confirmation::NackResult {
                message_id: id,
                disposition,
            } if id == message_id && disposition == body.disposition => Ok(()),
            _ => Err(CliError::Http(format!(
                "nack not confirmed for {message_id}"
            ))),
        }
    }

    pub fn base_url(&self) -> &str {
        &self.base_url
    }

    pub fn api_key(&self) -> &str {
        &self.api_key
    }
}

#[cfg(test)]
mod catalog_orders;

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};
    use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
    use tokio::net::TcpListener;

    async fn check_confirmation(permanent: Option<bool>, body: &str, expected: bool) {
        check_response(permanent, "200 OK", body, body.len(), expected).await;
    }

    async fn check_response(
        permanent: Option<bool>,
        status: &str,
        body: &str,
        size: usize,
        expected: bool,
    ) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let client = HeraldClient::new(
            &format!("http://{}", listener.local_addr().unwrap()),
            "test",
        );
        let operation = async {
            match permanent {
                None => client.ack("demo", "msg_01").await,
                Some(value) => client.nack("demo", "msg_01", value).await,
            }
        };
        let mut requests = 0;
        let server = async {
            loop {
                let (socket, _) = listener.accept().await.unwrap();
                requests += 1;
                assert_eq!(requests, 1, "operation was repeated");
                let mut reader = BufReader::new(socket);
                let mut length = 0;
                loop {
                    let mut line = String::new();
                    assert_ne!(reader.read_line(&mut line).await.unwrap(), 0);
                    if line == "\r\n" {
                        break;
                    }
                    if let Some(value) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                        length = value.trim().parse::<usize>().unwrap();
                    }
                }
                let mut request = vec![0; length];
                reader.read_exact(&mut request).await.unwrap();
                if let Some(permanent) = permanent {
                    let disposition = if permanent { "dlq" } else { "requeue" };
                    assert_eq!(
                        serde_json::from_slice::<Value>(&request).unwrap(),
                        json!({"disposition": disposition})
                    );
                }
                let response = format!("HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {size}\r\nConnection: close\r\n\r\n{body}");
                reader
                    .get_mut()
                    .write_all(response.as_bytes())
                    .await
                    .unwrap();
            }
        };
        let result = tokio::select! {
            result = operation => result,
            _ = server => unreachable!(),
        };
        assert_eq!(requests, 1);
        assert_eq!(result.is_ok(), expected, "{body:?}: {result:?}");
    }

    #[tokio::test]
    async fn redirects_must_not_repeat_ack_or_nack() {
        for (operation, path) in [(None, "ack"), (Some(true), "nack")] {
            let redirect = format!(
                "307 Temporary Redirect\r\nLocation: /endpoints/demo/messages/msg_01/{path}"
            );
            check_response(operation, &redirect, "", 0, false).await;
        }
    }

    #[tokio::test]
    async fn ack_requires_positive_confirmation_for_requested_message() {
        check_confirmation(
            None,
            r#"{"object":"ack_result","message_id":"msg_01","acknowledged":true}"#,
            true,
        )
        .await;
        check_confirmation(
            None,
            r#"{"object":"ack_result","message_id":"msg_01","acknowledged":false}"#,
            false,
        )
        .await;
        check_confirmation(
            None,
            r#"{"object":"ack_result","message_id":"msg_02","acknowledged":true}"#,
            false,
        )
        .await;
        check_confirmation(
            None,
            r#"{"object":"nack_result","message_id":"msg_01","disposition":"dlq"}"#,
            false,
        )
        .await;
    }

    #[tokio::test]
    async fn rejects_mixed_ack_and_nack_confirmations() {
        check_confirmation(
            None,
            r#"{"object":"ack_result","message_id":"msg_01","acknowledged":true,"disposition":"requeue"}"#,
            false,
        )
        .await;
        check_confirmation(
            Some(true),
            r#"{"object":"nack_result","message_id":"msg_01","disposition":"dlq","acknowledged":true}"#,
            false,
        )
        .await;
    }

    #[tokio::test]
    async fn rejects_truncated_and_empty_confirmations() {
        for (operation, valid) in [
            (
                None,
                r#"{"object":"ack_result","message_id":"msg_01","acknowledged":true}"#,
            ),
            (
                Some(true),
                r#"{"object":"nack_result","message_id":"msg_01","disposition":"dlq"}"#,
            ),
        ] {
            check_response(operation, "200 OK", valid, valid.len() + 1, false).await;
            check_response(operation, "200 OK", "{", 101, false).await;
            check_confirmation(operation, "{", false).await;
            check_confirmation(operation, "", false).await;
        }
    }

    #[tokio::test]
    async fn nack_requires_requested_disposition() {
        let requeue = r#"{"object":"nack_result","message_id":"msg_01","disposition":"requeue"}"#;
        let dlq = r#"{"object":"nack_result","message_id":"msg_01","disposition":"dlq"}"#;
        check_confirmation(Some(true), &dlq.replace("msg_01", "msg_02"), false).await;
        check_confirmation(Some(true), requeue, false).await;
        check_confirmation(Some(false), dlq, false).await;
        check_confirmation(Some(true), dlq, true).await;
        check_confirmation(Some(false), requeue, true).await;
    }

    #[tokio::test]
    async fn rejects_oversized_confirmations() {
        for (operation, valid) in [
            (
                None,
                r#"{"object":"ack_result","message_id":"msg_01","acknowledged":true}"#,
            ),
            (
                Some(false),
                r#"{"object":"nack_result","message_id":"msg_01","disposition":"requeue"}"#,
            ),
        ] {
            let mut padded = format!("{valid:MAX_CONFIRMATION_BYTES$}");
            check_confirmation(operation, &padded, true).await;
            padded.push(' ');
            check_confirmation(operation, &padded, false).await;
        }
    }

    #[tokio::test]
    async fn poll_rejects_redirect_before_following_location() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let client = HeraldClient::new(&url, "test-key");
        let server = async {
            let (mut socket, _) = listener.accept().await.unwrap();
            let mut lines = BufReader::new(&mut socket).lines();
            while !lines.next_line().await.unwrap().unwrap().is_empty() {}
            socket.write_all(b"HTTP/1.1 307 Temporary Redirect\r\nLocation: /next\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").await.unwrap();
            drop(socket);
            listener.accept().await.unwrap();
            panic!("poll followed redirect");
        };
        tokio::select! {
            result = client.poll("demo", 1, 30) => assert!(result.unwrap_err().to_string().contains("307")),
            _ = server => unreachable!(),
        }
    }

    async fn poll_with_response(body: Value) -> Result<Vec<QueueMessage>, CliError> {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let client = HeraldClient::new(&url, "test-key");
        let server = async {
            let (mut socket, _) = listener.accept().await.unwrap();
            let mut lines = BufReader::new(&mut socket).lines();
            while !lines.next_line().await.unwrap().unwrap().is_empty() {}

            let body = body.to_string();
            let response = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
                body.len()
            );
            socket.write_all(response.as_bytes()).await.unwrap();
        };
        tokio::time::timeout(std::time::Duration::from_secs(5), async {
            let (_, result) = tokio::join!(server, client.poll("demo", 1, 30));
            result
        })
        .await
        .expect("local poll timed out")
    }

    #[tokio::test]
    async fn poll_rejects_missing_data() {
        let body = json!({"object": "list", "queue_depth": 2, "has_more": true});
        assert!(poll_with_response(body).await.is_err());
    }

    #[tokio::test]
    async fn poll_rejects_missing_data_at_zero_depth() {
        let body = json!({"object": "list", "queue_depth": 0, "has_more": false});
        assert!(poll_with_response(body).await.is_err());
    }

    #[tokio::test]
    async fn poll_accepts_explicit_empty_data() {
        let body = json!({"object": "list", "data": [], "queue_depth": 0, "has_more": false});
        assert!(poll_with_response(body).await.unwrap().is_empty());
    }

    #[tokio::test]
    async fn poll_preserves_messages() {
        let message = json!({
            "message_id": "msg_1234",
            "fingerprint": "fp_abcd",
            "body": "demo",
            "headers": {"x-test": "sample"},
            "received_at": 1700000000,
            "deliver_count": 1,
            "encryption": "none",
            "key_version": null
        });
        let body = json!({
            "object": "list", "data": [message], "queue_depth": 0, "has_more": false
        });
        let messages = poll_with_response(body.clone()).await.unwrap();
        assert_eq!(serde_json::to_value(messages).unwrap(), body["data"]);
    }
}
