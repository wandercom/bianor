use serde::{Deserialize, Serialize};

use crate::error::CliError;

/// Herald API client for polling, ACK, and NACK operations.
pub struct HeraldClient {
    base_url: String,
    api_key: String,
    http: reqwest::Client,
    ack_http: reqwest::Client,
}

#[derive(Debug, Deserialize)]
pub struct PollResponse {
    #[serde(default)]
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

impl HeraldClient {
    pub fn new(base_url: &str, api_key: &str) -> Self {
        let builder = || reqwest::Client::builder().timeout(std::time::Duration::from_secs(30));
        let http = builder().build().expect("failed to build HTTP client");
        // A redirect or retry could repeat a queue mutation.
        let ack_http = builder()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .build()
            .expect("failed to build acknowledgement client");

        Self {
            base_url: base_url.trim_end_matches('/').to_string(),
            api_key: api_key.to_string(),
            http,
            ack_http,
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
            .ack_http
            .post(&url)
            .header("Authorization", format!("Bearer {}", self.api_key))
            .send()
            .await
            .map_err(|e| CliError::Http(e.to_string()))?;

        if !resp.status().is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(CliError::Http(format!("ack failed: {body}")));
        }

        let confirmation = resp
            .json::<Confirmation>()
            .await
            .map_err(|e| CliError::Http(format!("invalid ack confirmation: {e}")))?;
        match confirmation {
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
            .ack_http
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

        let confirmation = resp
            .json::<Confirmation>()
            .await
            .map_err(|e| CliError::Http(format!("invalid nack confirmation: {e}")))?;
        match confirmation {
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
mod tests {
    use super::*;
    use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
    use tokio::net::TcpListener;

    async fn check_confirmation(permanent: Option<bool>, body: &str, expected: bool) {
        check_response(permanent, "200 OK", body, expected).await;
    }

    async fn check_response(permanent: Option<bool>, status: &str, body: &str, expected: bool) {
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
                reader.read_exact(&mut vec![0; length]).await.unwrap();
                let size = if body == "{" { 101 } else { body.len() };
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
            check_response(operation, &redirect, "", false).await;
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
        for operation in [None, Some(true)] {
            check_confirmation(operation, "{", false).await;
            check_confirmation(operation, "", false).await;
        }
    }

    #[tokio::test]
    async fn nack_requires_requested_disposition() {
        let requeue = r#"{"object":"nack_result","message_id":"msg_01","disposition":"requeue"}"#;
        let dlq = r#"{"object":"nack_result","message_id":"msg_01","disposition":"dlq"}"#;
        check_confirmation(Some(true), requeue, false).await;
        check_confirmation(Some(false), dlq, false).await;
        check_confirmation(Some(true), dlq, true).await;
        check_confirmation(Some(false), requeue, true).await;
    }
}
