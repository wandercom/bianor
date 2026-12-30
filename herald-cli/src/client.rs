use serde::{Deserialize, Serialize};

use crate::error::CliError;

/// Herald API client for polling, ACK, and NACK operations.
pub struct HeraldClient {
    base_url: String,
    api_key: String,
    http: reqwest::Client,
}

#[derive(Debug, Deserialize)]
pub struct PollResponse {
    pub data: Vec<QueueMessage>,
    #[serde(default)]
    pub has_more: bool,
    #[serde(default)]
    pub queue_depth: u64,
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

impl HeraldClient {
    pub fn new(base_url: &str, api_key: &str) -> Self {
        let http = reqwest::Client::builder()
            .timeout(std::time::Duration::from_secs(30))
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

        if !resp.status().is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(CliError::Http(format!("ack failed: {body}")));
        }

        Ok(())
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

        if !resp.status().is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(CliError::Http(format!("nack failed: {body}")));
        }

        Ok(())
    }

    pub fn base_url(&self) -> &str {
        &self.base_url
    }

    pub fn api_key(&self) -> &str {
        &self.api_key
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};
    use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
    use tokio::net::TcpListener;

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
