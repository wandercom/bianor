use axum::body::Bytes;
use axum::extract::State;
use axum::http::{HeaderMap, StatusCode};
use axum::response::IntoResponse;
use axum::Json;
use rand::RngCore;
use redis::AsyncCommands;
use serde::Deserialize;
use serde_json::json;
use subtle::ConstantTimeEq;

use crate::auth::{self, CustomerConfig, IngestAuth};
use crate::config::Tier;
use crate::error::HeraldError;
use crate::queue;
use crate::state::AppState;

#[derive(Deserialize)]
pub struct RegisterRequest {
    /// Desired customer ID. Must match `^[a-z0-9][a-z0-9-]{2,31}$` and not
    /// collide with a reserved top-level path segment.
    pub customer_id: String,
    /// Optional ingest authentication config for webhook providers.
    #[serde(default)]
    pub ingest_auth: Option<IngestAuth>,
    /// Optional per-customer configuration (encryption mode, retention, etc.).
    #[serde(default)]
    pub config: Option<CustomerConfig>,
}

/// Reserved customer_ids that would collide with top-level routes or look
/// like service identifiers. Kept lowercase; matched after validation.
const RESERVED_CUSTOMER_IDS: &[&str] = &[
    "account", "ack", "admin", "api", "billing", "dlq", "docs", "endpoints",
    "health", "heartbeat", "login", "logout", "messages", "nack", "queue",
    "register", "root", "stream", "stripe", "system", "www",
];

/// Per-IP rate limits for /register (defends against bulk credential generation).
const REGISTER_BURST_PER_MIN: u64 = 5;
const REGISTER_DAILY_LIMIT: u64 = 50;

/// POST /register
/// Creates a new account with a generated API key. Returns the key.
/// Existing accounts require their current bearer key for updates (200), otherwise 409.
/// Brand-new accounts return HTTP 201.
///
/// If HERALD_REGISTER_SECRET is set, send it in X-Register-Secret alongside
/// the owner's bearer key. Creation also accepts the secret as a bearer token.
pub async fn register(
    State(state): State<AppState>,
    headers: HeaderMap,
    body: Bytes,
) -> Result<impl IntoResponse, HeraldError> {
    check_register_secret(&headers, state.config.register_secret.as_deref())?;

    let mut conn = state.redis.clone();

    // Per-IP rate limit. Falls back to a shared "unknown" bucket if neither
    // X-Forwarded-For nor X-Real-IP is set (deployments fronted by a proxy
    // should set one of these).
    let ip = client_ip(&headers).unwrap_or_else(|| "unknown".into());
    enforce_register_rate_limit(&mut conn, &ip).await?;

    // Parse body manually (can't use Json extractor since we already extracted headers)
    let body: RegisterRequest = serde_json::from_slice(&body)
        .map_err(|e| HeraldError::BadRequest(format!("invalid request body: {e}")))?;

    validate_customer_id(&body.customer_id)?;

    // Generate API key: hrl_sk_{random_hex}
    let mut key_bytes = [0u8; 24];
    rand::thread_rng().fill_bytes(&mut key_bytes);
    let api_key = format!("hrl_sk_{}", hex::encode(key_bytes));

    let created_at = queue::now_seconds();

    // Prepare both values before the claim so encoding cannot strand a name.
    let ingest_auth = body
        .ingest_auth
        .as_ref()
        .map(|auth| auth::encode_ingest_auth(auth, &state.config.service_encryption_key))
        .transpose()?;
    let config = body.config.as_ref().map(auth::encode_customer_config).transpose()?;

    let claimed = auth::claim_account(
        &mut conn,
        &api_key,
        &body.customer_id,
        Tier::Free,
        created_at,
        ingest_auth.as_deref(),
        config.as_deref(),
    )
    .await?;
    let existing = if claimed {
        None
    } else {
        let current: String = conn.get(format!("customer_apikey:{}", body.customer_id)).await?;
        if !is_owner(&headers, &current) {
            return Ok((
                StatusCode::CONFLICT,
                Json(json!({"error": {
                    "type": "invalid_request",
                    "code": "customer_id_taken",
                    "message": "customer_id is taken"
                }})),
            ));
        }
        Some(auth::lookup_account(&mut conn, &current).await?)
    };

    if let Some(account) = existing {
        if let Some(encoded) = ingest_auth.as_deref() {
            auth::store_ingest_auth(&mut conn, &body.customer_id, encoded).await?;
        }
        if let Some(json) = config.as_deref() {
            auth::store_customer_config(&mut conn, &body.customer_id, json).await?;
        }
        return Ok((
            StatusCode::OK,
            Json(json!({
                "object": "account",
                "customer_id": body.customer_id,
                "created": account.created_at,
            })),
        ));
    }

    tracing::info!(
        customer_id = %body.customer_id,
        has_ingest_auth = body.ingest_auth.is_some(),
        "registered new account"
    );

    Ok((
        StatusCode::CREATED,
        Json(json!({
            "object": "account",
            "customer_id": body.customer_id,
            "api_key": api_key,
            "created": created_at,
        })),
    ))
}

fn check_register_secret(headers: &HeaderMap, secret: Option<&str>) -> Result<(), HeraldError> {
    let Some(expected) = secret else {
        return Ok(());
    };

    // An explicit secret takes precedence, even when invalid.
    let token;
    let provided = match headers.get("x-register-secret") {
        Some(value) => value.as_bytes(),
        None => {
            token = auth::extract_bearer_from_headers(headers)
                .map_err(|_| HeraldError::Unauthorized("register requires authorization".into()))?;
            token.as_bytes()
        }
    };

    if !bool::from(provided.ct_eq(expected.as_bytes())) {
        return Err(HeraldError::Unauthorized("invalid register secret".into()));
    }
    Ok(())
}

fn is_owner(headers: &HeaderMap, current: &str) -> bool {
    auth::extract_bearer_from_headers(headers)
        .is_ok_and(|token| bool::from(token.as_bytes().ct_eq(current.as_bytes())))
}

fn validate_customer_id(id: &str) -> Result<(), HeraldError> {
    let len = id.len();
    if !(3..=32).contains(&len) {
        return Err(HeraldError::BadRequest(
            "customer_id must be 3-32 characters".into(),
        ));
    }

    let bytes = id.as_bytes();
    let first = bytes[0];
    if !matches!(first, b'a'..=b'z' | b'0'..=b'9') {
        return Err(HeraldError::BadRequest(
            "customer_id must start with a lowercase letter or digit".into(),
        ));
    }
    for b in bytes {
        if !matches!(b, b'a'..=b'z' | b'0'..=b'9' | b'-') {
            return Err(HeraldError::BadRequest(
                "customer_id may contain only lowercase letters, digits, and hyphens".into(),
            ));
        }
    }

    if RESERVED_CUSTOMER_IDS.contains(&id) {
        return Err(HeraldError::BadRequest(format!(
            "customer_id '{id}' is reserved"
        )));
    }

    Ok(())
}

fn client_ip(headers: &HeaderMap) -> Option<String> {
    headers
        .get("x-forwarded-for")
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.split(',').next())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .or_else(|| {
            headers
                .get("x-real-ip")
                .and_then(|v| v.to_str().ok())
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
        })
}

async fn enforce_register_rate_limit(
    conn: &mut redis::aio::MultiplexedConnection,
    ip: &str,
) -> Result<(), HeraldError> {
    let burst_key = format!("register_burst:{ip}");
    let daily_key = format!("register_daily:{ip}");

    let burst_count: u64 = conn.incr(&burst_key, 1u64).await?;
    if burst_count == 1 {
        let _: () = conn.expire(&burst_key, 60).await?;
    }
    if burst_count > REGISTER_BURST_PER_MIN {
        return Err(HeraldError::RateLimited);
    }

    let daily_count: u64 = conn.incr(&daily_key, 1u64).await?;
    if daily_count == 1 {
        let _: () = conn.expire(&daily_key, 86400).await?;
    }
    if daily_count > REGISTER_DAILY_LIMIT {
        return Err(HeraldError::RateLimited);
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn registration_secret_and_owner_key_are_independent() {
        let mut headers = HeaderMap::new();
        let secret = Some("sample-secret");
        headers.insert("authorization", "Bearer sample-key".parse().unwrap());
        assert!(check_register_secret(&headers, secret).is_err());
        headers.insert("x-register-secret", "wrong".parse().unwrap());
        assert!(check_register_secret(&headers, secret).is_err());
        headers.insert("x-register-secret", "sample-secret".parse().unwrap());
        assert!(check_register_secret(&headers, secret).is_ok());
        assert!(is_owner(&headers, "sample-key"));
        assert!(!is_owner(&headers, "different-key"));

        headers.insert("authorization", "Bearer sample-secret".parse().unwrap());
        headers.insert("x-register-secret", "wrong".parse().unwrap());
        assert!(check_register_secret(&headers, secret).is_err());
        headers.remove("x-register-secret");
        assert!(check_register_secret(&headers, secret).is_ok());
        assert!(!is_owner(&headers, "sample-key"));
    }

    #[test]
    fn only_current_bearer_can_update() {
        let mut headers = HeaderMap::new();
        assert!(!is_owner(&headers, "sample-key"));
        for token in ["Bearer other-key", "Basic sample-key", "Bearer sample-key"] {
            headers.insert("authorization", token.parse().unwrap());
            assert_eq!(is_owner(&headers, "sample-key"), token == "Bearer sample-key");
        }
    }

    #[test]
    fn test_validate_customer_id_accepts_simple() {
        assert!(validate_customer_id("my-agent").is_ok());
        assert!(validate_customer_id("agent42").is_ok());
        assert!(validate_customer_id("abc").is_ok());
    }

    #[test]
    fn test_validate_customer_id_rejects_too_short() {
        assert!(validate_customer_id("ab").is_err());
    }

    #[test]
    fn test_validate_customer_id_rejects_too_long() {
        let long = "a".repeat(33);
        assert!(validate_customer_id(&long).is_err());
    }

    #[test]
    fn test_validate_customer_id_rejects_uppercase() {
        assert!(validate_customer_id("MyAgent").is_err());
    }

    #[test]
    fn test_validate_customer_id_rejects_underscore() {
        assert!(validate_customer_id("my_agent").is_err());
    }

    #[test]
    fn test_validate_customer_id_rejects_leading_hyphen() {
        assert!(validate_customer_id("-agent").is_err());
    }

    #[test]
    fn test_validate_customer_id_rejects_colon() {
        assert!(validate_customer_id("agent:1").is_err());
    }

    #[test]
    fn test_validate_customer_id_rejects_reserved() {
        for &name in RESERVED_CUSTOMER_IDS {
            assert!(
                validate_customer_id(name).is_err(),
                "expected {name} to be rejected"
            );
        }
    }

    #[test]
    fn test_client_ip_prefers_xff() {
        let mut h = HeaderMap::new();
        h.insert("x-forwarded-for", "203.0.113.5, 10.0.0.1".parse().unwrap());
        h.insert("x-real-ip", "10.0.0.1".parse().unwrap());
        assert_eq!(client_ip(&h).as_deref(), Some("203.0.113.5"));
    }

    #[test]
    fn test_client_ip_falls_back_to_xri() {
        let mut h = HeaderMap::new();
        h.insert("x-real-ip", "203.0.113.7".parse().unwrap());
        assert_eq!(client_ip(&h).as_deref(), Some("203.0.113.7"));
    }

    #[test]
    fn test_client_ip_none_when_missing() {
        let h = HeaderMap::new();
        assert!(client_ip(&h).is_none());
    }
}

#[cfg(test)]
mod registration_http {
    use super::*;
    use crate::config::Config;
    use axum::{routing::post, Router};
    use serde_json::Value;
    use std::process::{Child, Command};
    use std::time::Duration;

    struct Server {
        redis: Child,
        socket: String,
        conn: redis::aio::MultiplexedConnection,
        url: String,
        client: reqwest::Client,
        task: tokio::task::JoinHandle<()>,
    }

    impl Drop for Server {
        fn drop(&mut self) {
            self.task.abort();
            let _ = self.redis.kill();
            let _ = self.redis.wait();
            let _ = std::fs::remove_file(&self.socket);
        }
    }

    impl Server {
        async fn start(secret: Option<&str>, fail_publish: bool) -> Self {
            let socket = format!("/tmp/register-{}.sock", uuid::Uuid::new_v4());
            let mut command = Command::new("redis-server");
            command.args([
                "--loglevel",
                "warning",
                "--port",
                "0",
                "--unixsocket",
                &socket,
                "--save",
                "",
                "--appendonly",
                "no",
            ]);
            if fail_publish {
                // Fail the final settings write after the claim and account writes.
                command.args(["--rename-command", "MSET", ""]);
            }
            let mut redis = command.spawn().unwrap();
            let redis_url = format!("redis+unix://{socket}");
            let client = redis::Client::open(redis_url.as_str()).unwrap();
            let connection = tokio::time::timeout(Duration::from_secs(5), async {
                loop {
                    if let Ok(conn) = client.get_multiplexed_async_connection().await {
                        break conn;
                    }
                    tokio::time::sleep(Duration::from_millis(20)).await;
                }
            })
            .await;
            let conn = connection.unwrap_or_else(|_| {
                let _ = redis.kill();
                let _ = redis.wait();
                panic!("private Redis failed to start")
            });
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let listen_addr = listener.local_addr().unwrap().to_string();
            let url = format!("http://{listen_addr}/register");
            let app = Router::new()
                .route("/register", post(register))
                .layer(tower_http::trace::TraceLayer::new_for_http())
                .with_state(AppState {
                    redis: conn.clone(),
                    config: Config {
                        redis_url,
                        listen_addr,
                        service_encryption_key: [42; 32],
                        register_secret: secret.map(str::to_owned),
                        stripe_api_key: None,
                        stripe_webhook_secret: None,
                        base_url: String::new(),
                    },
                });
            let task = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
            Self {
                redis,
                socket,
                conn,
                url,
                task,
                client: reqwest::Client::builder()
                    .no_proxy()
                    .timeout(Duration::from_secs(5))
                    .build()
                    .unwrap(),
            }
        }

        fn request(&self, days: u32) -> reqwest::RequestBuilder {
            self.client.post(&self.url).json(&json!({
                "customer_id": "sample-agent",
                "ingest_auth": {"type": "bearer", "secret": format!("sample-{days}")},
                "config": {"retention_days": days}
            }))
        }

        async fn check_settings(&mut self, days: u32) {
            let auth = auth::load_ingest_auth(&mut self.conn, "sample-agent", &[42; 32])
                .await
                .unwrap();
            assert!(
                matches!(auth, Some(IngestAuth::Bearer {secret}) if secret == format!("sample-{days}"))
            );
            let config = auth::load_customer_config(&mut self.conn, "sample-agent")
                .await
                .unwrap();
            assert_eq!(config.retention_days, Some(days));
        }
    }

    async fn response(request: reqwest::RequestBuilder, expected: StatusCode) -> Value {
        let result = request.send().await.unwrap();
        assert_eq!(result.status(), expected);
        assert_eq!(result.headers()["content-type"], "application/json");
        let body: Value = result.json().await.unwrap();
        if expected != StatusCode::CREATED {
            let text = body.to_string();
            assert!(!text.contains("api_key") && !text.contains("hrl_sk_"));
        }
        body
    }

    #[tokio::test]
    async fn registration_http_owner_and_conflict() {
        use std::sync::{Arc, Mutex};

        #[derive(Default)]
        struct Logs(Mutex<Vec<u8>>);

        impl std::io::Write for &Logs {
            fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
                self.0.lock().unwrap().write(bytes)
            }

            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }

        let logs = Arc::new(Logs::default());
        let subscriber = tracing_subscriber::fmt()
            .with_max_level(tracing::Level::DEBUG)
            .with_ansi(false)
            .with_writer(logs.clone())
            .finish();
        // With only one dispatcher, tracing can cache a parallel test thread's
        // lack of interest when it first encounters the same log statement.
        let _other_threads = tracing::Dispatch::new(tracing::subscriber::NoSubscriber::new());
        let _guard = tracing::subscriber::set_default(subscriber);
        let mut server = Server::start(None, false).await;
        let created = response(server.request(2), StatusCode::CREATED).await;
        let key = created["api_key"].as_str().unwrap();
        assert!(key.starts_with("hrl_sk_"));
        assert_eq!(created["customer_id"], "sample-agent");
        assert_eq!(created["object"], "account");
        assert!(created["created"].is_number());
        server.check_settings(2).await;
        let records = [
            "customer_apikey:sample-agent",
            &format!("apikey:{key}"),
            "ingest_auth:sample-agent",
            "config:sample-agent",
        ];
        let before: Vec<String> = server.conn.mget(&records).await.unwrap();
        for request in [server.request(3), server.request(3).bearer_auth("wrong")] {
            let denied = response(request, StatusCode::CONFLICT).await;
            let after: Vec<String> = server.conn.mget(&records).await.unwrap();
            assert!(before == after, "denial changed stored account data");
            server.check_settings(2).await;
            assert_eq!(denied["error"]["code"], "customer_id_taken");
            assert_eq!(denied["error"]["type"], "invalid_request");
        }
        let updated = response(server.request(4).bearer_auth(key), StatusCode::OK).await;
        assert_eq!(updated["created"], created["created"]);
        server.check_settings(4).await;
        let output = String::from_utf8(logs.0.lock().unwrap().clone()).unwrap();
        assert!(output.contains("sample-agent"), "missing registration log");
        assert!(output.contains("status=409"), "missing conflict trace");
        assert!(!output.contains(key) && !output.contains("hrl_sk_"));
    }

    #[tokio::test]
    async fn registration_guards_writes_and_only_issues_one_key() {
        let mut server = Server::start(Some("sample-secret"), false).await;
        // An account created before the atomic claim has two independent records.
        let key = "hrl_sk_0123456789abcdef0123456789abcdef0123456789abcdef";
        let created = 1_700_000_123;
        auth::register_account(&mut server.conn, key, "sample-agent", Tier::Pro, created)
            .await
            .unwrap();
        let _: () = server
            .conn
            .set("customer_apikey:sample-agent", key)
            .await
            .unwrap();

        // The registration secret alone must not recover a lost key or grant an update.
        let denied = response(
            server.request(3).bearer_auth("sample-secret"),
            StatusCode::CONFLICT,
        )
        .await;
        assert_eq!(
            denied,
            json!({"error": {
                "type": "invalid_request",
                "code": "customer_id_taken",
                "message": "customer_id is taken"
            }})
        );
        for pattern in ["ingest_auth:*", "config:*"] {
            let keys: Vec<String> = server.conn.keys(pattern).await.unwrap();
            assert!(keys.is_empty());
        }

        let owner = server
            .request(4)
            .bearer_auth(key)
            .header("x-register-secret", "sample-secret");
        let updated = response(owner, StatusCode::OK).await;
        assert!(!updated.to_string().contains(key));
        assert_eq!(updated["created"], created);
        server.check_settings(4).await;
        let account = auth::lookup_account(&mut server.conn, key).await.unwrap();
        assert_eq!(account.tier, Tier::Pro);
        let accounts: Vec<String> = server.conn.keys("apikey:*").await.unwrap();
        assert_eq!(accounts.len(), 1);
    }

    #[tokio::test]
    async fn registration_http_secret_before_claim_or_update() {
        let mut server = Server::start(Some("sample-secret"), false).await;
        response(server.request(1), StatusCode::UNAUTHORIZED).await;
        response(
            server.request(1).bearer_auth("wrong"),
            StatusCode::UNAUTHORIZED,
        )
        .await;
        response(
            server.client.post(&server.url).body("{"),
            StatusCode::UNAUTHORIZED,
        )
        .await;
        let keys: Vec<String> = server.conn.keys("*").await.unwrap();
        assert!(
            keys.is_empty(),
            "invalid secrets must be rejected before any Redis writes"
        );
        let created = response(
            server.request(2).bearer_auth("sample-secret"),
            StatusCode::CREATED,
        )
        .await;
        let owner = || {
            server
                .request(3)
                .bearer_auth(created["api_key"].as_str().unwrap())
        };
        response(owner(), StatusCode::UNAUTHORIZED).await;
        response(
            owner().header("x-register-secret", "wrong"),
            StatusCode::UNAUTHORIZED,
        )
        .await;
        let update = owner().header("x-register-secret", "sample-secret");
        server.check_settings(2).await;
        response(update, StatusCode::OK).await;
        server.check_settings(3).await;
    }

    #[tokio::test]
    async fn registration_http_concurrent_claim() {
        let mut server = Server::start(None, false).await;
        let (a, b) = tokio::join!(server.request(2).send(), server.request(3).send());
        let mut results = [(a.unwrap(), 2), (b.unwrap(), 3)];
        results.sort_by_key(|(r, _)| r.status().as_u16());
        let [(winner, days), (loser, _)] = results;
        assert_eq!(winner.status(), StatusCode::CREATED);
        assert_eq!(loser.status(), StatusCode::CONFLICT);
        let denial = loser.text().await.unwrap();
        assert!(!denial.contains("api_key") && !denial.contains("hrl_sk_"));
        let body = winner.json::<Value>().await.unwrap();
        let key: String = server
            .conn
            .get("customer_apikey:sample-agent")
            .await
            .unwrap();
        assert!(body["api_key"] == key);
        let accounts: Vec<String> = server.conn.keys("apikey:*").await.unwrap();
        assert_eq!(accounts.len(), 1);
        server.check_settings(days).await;
    }

    #[tokio::test]
    async fn registration_http_rollback() {
        let mut server = Server::start(None, true).await;
        response(server.request(2), StatusCode::INTERNAL_SERVER_ERROR).await;
        for pattern in ["customer_apikey:*", "apikey:*", "ingest_auth:*", "config:*"] {
            let keys: Vec<String> = server.conn.keys(pattern).await.unwrap();
            assert!(keys.is_empty(), "unexpected records for {pattern}");
        }
        response(
            server
                .client
                .post(&server.url)
                .json(&json!({"customer_id":"sample-agent"})),
            StatusCode::CREATED,
        )
        .await;
    }

    #[tokio::test]
    async fn new_registration_cannot_fail_on_a_later_settings_write() {
        let mut server = Server::start(None, true).await;
        // An interrupted legacy registration could leave settings without a claim.
        let config = r#"{"encryption":"service","retention_days":5}"#;
        let _: () = server
            .conn
            .set("config:sample-agent", config)
            .await
            .unwrap();
        response(server.request(2), StatusCode::INTERNAL_SERVER_ERROR).await;
        let stored: String = server.conn.get("config:sample-agent").await.unwrap();
        assert_eq!(stored, config);
        for pattern in ["customer_apikey:*", "apikey:*", "ingest_auth:*"] {
            let keys: Vec<String> = server.conn.keys(pattern).await.unwrap();
            assert!(keys.is_empty(), "unexpected records for {pattern}");
        }
    }
}
