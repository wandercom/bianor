mod auth;
mod billing;
mod config;
mod crypto;
mod error;
mod queue;
mod routes;
mod state;

use std::process::ExitCode;
use std::time::Duration;

use axum::extract::State;
use axum::http::StatusCode;
use axum::routing::{get, post};
use axum::Router;
use tower_http::trace::TraceLayer;
use tracing_subscriber::EnvFilter;

use crate::billing::TierChangeRequest;
use crate::config::Config;
use crate::error::HeraldError;
use crate::state::AppState;

fn parse_command(args: &[String]) -> Result<Option<TierChangeRequest<'_>>, &'static str> {
    match args {
        [] => Ok(None),
        [command, customer_id, tier] if command == "set-tier" => Ok(Some(TierChangeRequest {
            customer_id,
            tier: billing::parse_tier(tier)
                .map_err(|_| "expected tier free, standard, pro or enterprise")?,
        })),
        _ => Err("usage: herald-server [set-tier CUSTOMER_ID TIER]"),
    }
}

#[tokio::main]
async fn main() -> ExitCode {
    // Initialize structured logging
    tracing_subscriber::fmt()
        .with_env_filter(
            EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")),
        )
        .json()
        .init();

    match run().await {
        Ok(()) => ExitCode::SUCCESS,
        Err(message) => {
            eprintln!("{message}");
            ExitCode::FAILURE
        }
    }
}

async fn run() -> Result<(), &'static str> {
    let args = std::env::args_os()
        .skip(1)
        .map(|arg| arg.into_string().map_err(|_| "invalid command argument"))
        .collect::<Result<Vec<_>, _>>()?;
    let change = parse_command(&args)?;
    let config = Config::from_env();

    let redis_client =
        redis::Client::open(config.redis_url.as_str()).map_err(|_| "invalid Redis URL")?;
    let redis = redis_client
        .get_multiplexed_async_connection()
        .await
        .map_err(|_| "failed to connect to Redis")?;
    execute(AppState { redis, config }, change).await
}

async fn execute(
    mut state: AppState,
    change: Option<TierChangeRequest<'_>>,
) -> Result<(), &'static str> {
    if let Some(change) = change {
        return billing::upgrade_tier(&mut state.redis, change.customer_id, change.tier)
            .await
            .map_err(|err| match err {
                HeraldError::NotFound(_) => "unknown account",
                _ => "failed to update tier",
            });
    }

    tracing::info!(listen_addr = %state.config.listen_addr, "starting herald-server");

    // Start the reaper background task
    let reaper_state = state.clone();
    tokio::spawn(async move {
        let mut interval = tokio::time::interval(Duration::from_secs(10));
        loop {
            interval.tick().await;
            let mut conn = reaper_state.redis.clone();
            if let Err(e) = queue::reap_expired(&mut conn, 3).await {
                tracing::error!(error = %e, "reaper error");
            }
        }
    });

    let listener = tokio::net::TcpListener::bind(&state.config.listen_addr)
        .await
        .expect("failed to bind");

    tracing::info!(addr = %state.config.listen_addr, "herald-server listening");
    axum::serve(listener, router(state))
        .await
        .expect("server error");
    Ok(())
}

fn router(state: AppState) -> Router {
    Router::new()
        // Account registration (no auth — returns API key)
        .route("/register", post(routes::register::register))
        // Billing and tier management
        .route("/account/billing", get(billing::get_billing))
        .route("/account/tier", post(billing::set_tier))
        .route("/stripe/webhook", post(billing::stripe_webhook))
        // Inbound webhook ingestion (no auth — providers POST freely)
        .route(
            "/{customer_id}/{endpoint_name}",
            post(routes::ingest::ingest_webhook),
        )
        // Agent polling and management (auth required) — resource-oriented paths
        .route(
            "/endpoints/{endpoint_name}/messages",
            get(routes::agent::poll_messages),
        )
        .route(
            "/endpoints/{endpoint_name}/messages/ack",
            post(routes::agent::batch_ack_messages),
        )
        .route(
            "/endpoints/{endpoint_name}/messages/{message_id}/ack",
            post(routes::agent::ack_message),
        )
        .route(
            "/endpoints/{endpoint_name}/messages/{message_id}/nack",
            post(routes::agent::nack_message),
        )
        .route(
            "/endpoints/{endpoint_name}/messages/{message_id}/heartbeat",
            post(routes::agent::heartbeat),
        )
        // WebSocket streaming
        .route(
            "/endpoints/{endpoint_name}/stream",
            get(routes::websocket::websocket_handler),
        )
        // Health check (landing page + docs moved to jmcentire/herald-tools,
        // served from herald.tools/ — this app now serves only the API at
        // proxy.herald.tools/...)
        .route("/health", get(health_check))
        // A query string can contain credentials even on a rejected request.
        .layer(
            TraceLayer::new_for_http().make_span_with(|request: &axum::extract::Request| {
                tracing::debug_span!(
                    "request",
                    method = %request.method(),
                    uri = %request.uri().path(),
                    version = ?request.version(),
                )
            }),
        )
        .with_state(state)
}

async fn health_check(State(mut state): State<AppState>) -> (StatusCode, &'static str) {
    queue_health(&mut state.redis).await
}

async fn queue_health(conn: &mut impl redis::aio::ConnectionLike) -> (StatusCode, &'static str) {
    // Leave time for the HTTP response within Fly's five-second deadline.
    let ping = redis::cmd("PING");
    match tokio::time::timeout(Duration::from_secs(2), ping.query_async::<String>(conn)).await {
        Ok(Ok(reply)) if reply == "PONG" => (StatusCode::OK, "ok"),
        _ => (StatusCode::SERVICE_UNAVAILABLE, "unavailable"),
    }
}

#[cfg(test)]
mod tier_behavior {
    use super::*;
    use axum::body::{to_bytes, Body};
    use axum::handler::Handler;
    use axum::routing::any_service;
    use hmac::{Hmac, Mac};
    use http::Request;
    use redis::AsyncCommands;
    use serde_json::json;
    use sha2::Sha256;
    use std::collections::HashMap;

    const ACCOUNT_KEY: &str = "fixture-account-key";
    const REGISTER_SECRET: &str = "fixture-registration-secret";
    const SIGNING_SECRET: &str = "fixture-signing-secret";
    const CREATED: i64 = 1_700_000_123;

    // Exercise the real router and Redis client without opening a network socket.
    // Only string reads and writes are needed before the ingestion size check.
    async fn fixture() -> AppState {
        use tokio::io::AsyncWriteExt;

        let (client, mut server) = tokio::io::duplex(4096);
        tokio::spawn(async move {
            let mut records = HashMap::<String, String>::new();
            let mut decoder = Default::default();
            while let Ok(value) = redis::parse_redis_value_async(&mut decoder, &mut server).await {
                let args: Vec<String> = redis::from_redis_value(&value).unwrap();
                let reply = match args[0].as_str() {
                    "CLIENT" => "+OK\r\n".to_owned(),
                    "GET" => match records.get(&args[1]) {
                        Some(s) => format!("${}\r\n{s}\r\n", s.len()),
                        None => "$-1\r\n".to_owned(),
                    },
                    "SET" | "MSET" => {
                        for pair in args[1..].chunks(2) {
                            records.insert(pair[0].clone(), pair[1].clone());
                        }
                        "+OK\r\n".to_owned()
                    }
                    _ => panic!("unexpected Redis command"),
                };
                server.write_all(reply.as_bytes()).await.unwrap();
            }
        });
        let (mut redis, driver) =
            redis::aio::MultiplexedConnection::new(&redis::RedisConnectionInfo::default(), client)
                .await
                .unwrap();
        tokio::spawn(driver);
        auth::register_account(
            &mut redis,
            ACCOUNT_KEY,
            "sample",
            config::Tier::Free,
            CREATED,
        )
        .await
        .unwrap();
        let _: () = redis
            .set("customer_apikey:sample", ACCOUNT_KEY)
            .await
            .unwrap();
        AppState {
            redis,
            config: Config {
                redis_url: String::new(),
                listen_addr: String::new(),
                service_encryption_key: [0; 32],
                register_secret: Some(REGISTER_SECRET.into()),
                stripe_api_key: None,
                stripe_webhook_secret: Some(SIGNING_SECRET.into()),
                base_url: String::new(),
            },
        }
    }

    async fn stored(state: &AppState) -> (String, Option<String>) {
        let mut conn = state.redis.clone();
        (
            conn.get(format!("apikey:{ACCOUNT_KEY}")).await.unwrap(),
            conn.get("tier:sample").await.unwrap(),
        )
    }

    async fn assert_tier(state: &AppState, tier: &str) {
        let (account, limit_tier) = stored(state).await;
        assert_eq!(limit_tier.as_deref(), Some(tier));
        assert_eq!(
            serde_json::from_str::<serde_json::Value>(&account).unwrap(),
            json!({"customer_id": "sample", "tier": tier, "created_at": CREATED})
        );
    }

    async fn check_response(app: &Router, request: Request<Body>, status: StatusCode) {
        let response = any_service(app.clone()).call(request, ()).await;
        assert_eq!(response.status(), status);
        let body = to_bytes(response.into_body(), 4096).await.unwrap();
        for secret in [ACCOUNT_KEY, REGISTER_SECRET, SIGNING_SECRET] {
            assert!(!String::from_utf8_lossy(&body).contains(secret));
        }
    }

    async fn assert_http_tier_changes_forbidden(state: &AppState) {
        let app = router(state.clone());
        let before = stored(state).await;
        for tier in ["free", "standard", "pro", "enterprise"] {
            for token in [
                None,
                Some(ACCOUNT_KEY),
                Some("wrong"),
                Some(REGISTER_SECRET),
            ] {
                let mut request =
                    Request::post("/account/tier").header("content-type", "application/json");
                if let Some(token) = token {
                    request = request.header("authorization", format!("Bearer {token}"));
                }
                let body = Body::from(json!({"tier": tier}).to_string());
                check_response(&app, request.body(body).unwrap(), StatusCode::FORBIDDEN).await;
                assert_eq!(stored(state).await, before);
            }
        }
    }

    #[tokio::test]
    async fn forbidden_changes_leave_free_payload_limit_in_force() {
        let state = fixture().await;
        assert_http_tier_changes_forbidden(&state).await;
        let request = Request::post("/sample/inbox")
            .body(Body::from(vec![0; 100_000]))
            .unwrap();
        check_response(&router(state), request, StatusCode::PAYLOAD_TOO_LARGE).await;
    }

    #[tokio::test]
    async fn paid_accounts_cannot_downgrade_over_http() {
        let state = fixture().await;
        let args = ["set-tier".into(), "sample".into(), "enterprise".into()];
        execute(state.clone(), parse_command(&args).unwrap())
            .await
            .unwrap();
        assert_http_tier_changes_forbidden(&state).await;
    }

    #[tokio::test]
    async fn tier_logs_and_command_errors_do_not_echo_keys() {
        use std::io;
        use std::sync::{Arc, Mutex};
        use tracing::instrument::WithSubscriber;

        #[derive(Default)]
        struct Logs(Mutex<Vec<u8>>);
        impl io::Write for &Logs {
            fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
                self.0.lock().unwrap().write(bytes)
            }
            fn flush(&mut self) -> io::Result<()> {
                Ok(())
            }
        }

        fn capture() -> (tracing::Dispatch, Arc<Logs>) {
            let logs = Arc::new(Logs::default());
            let subscriber = tracing_subscriber::fmt()
                .with_max_level(tracing::Level::DEBUG)
                .with_writer(logs.clone())
                .json()
                .finish();
            (tracing::Dispatch::new(subscriber), logs)
        }

        // Keep both dispatchers alive so parallel tests registering the same
        // tracing callsites cannot cache the interest of a single thread.
        let (relay, http_logs) = capture();
        let (command, cli_logs) = capture();
        let state = fixture().await;
        let request = Request::post(format!("/account/tier?token={ACCOUNT_KEY}"))
            .header("authorization", format!("Bearer {REGISTER_SECRET}"))
            .body(Body::empty())
            .unwrap();
        check_response(&router(state.clone()), request, StatusCode::FORBIDDEN)
            .with_subscriber(relay.clone())
            .await;
        let args = ["set-tier".into(), "sample".into(), "pro".into()];
        execute(state, parse_command(&args).unwrap())
            .with_subscriber(command)
            .await
            .unwrap();
        let invalid = ["set-tier".into(), "sample".into(), ACCOUNT_KEY.into()];
        let error = parse_command(&invalid).err().unwrap();
        for (logs, expected) in [(http_logs, "/account/tier"), (cli_logs, "tier updated")] {
            let output = String::from_utf8(logs.0.lock().unwrap().clone()).unwrap();
            assert!(output.contains(expected));
            assert!(!output.contains(ACCOUNT_KEY) && !output.contains(REGISTER_SECRET));
        }
        assert!(!error.contains(ACCOUNT_KEY));
    }

    fn webhook(event: &serde_json::Value, secret: &str) -> Request<Body> {
        let body = event.to_string();
        let mut mac = Hmac::<Sha256>::new_from_slice(secret.as_bytes()).unwrap();
        mac.update(format!("1700000000.{body}").as_bytes());
        let signature = hex::encode(mac.finalize().into_bytes());
        Request::post("/stripe/webhook")
            .header("stripe-signature", format!("t=1700000000,v1={signature}"))
            .body(Body::from(body))
            .unwrap()
    }

    #[tokio::test]
    async fn only_signed_events_change_tiers_and_keep_creation_time() {
        let state = fixture().await;
        let app = router(state.clone());
        let checkout = json!({
            "type": "checkout.session.completed",
            "data": {"object": {"client_reference_id": "sample", "metadata": {"herald_tier": "pro"}}}
        });
        let deletion = json!({
            "type": "customer.subscription.deleted",
            "data": {"object": {"metadata": {"herald_customer_id": "sample"}}}
        });
        for (event, tier) in [(checkout, "pro"), (deletion, "free")] {
            let before = stored(&state).await;
            check_response(&app, webhook(&event, "wrong"), StatusCode::UNAUTHORIZED).await;
            assert_eq!(stored(&state).await, before);
            check_response(&app, webhook(&event, SIGNING_SECRET), StatusCode::OK).await;
            assert_tier(&state, tier).await;
        }
    }

    #[test]
    fn only_an_empty_command_line_starts_the_server() {
        assert!(parse_command(&[]).unwrap().is_none());
        assert!(parse_command(&["set-tier".into()]).is_err());
        assert!(parse_command(&["serve".into()]).is_err());
        let extra = [
            "set-tier".into(),
            "sample".into(),
            "pro".into(),
            "extra".into(),
        ];
        assert!(parse_command(&extra).is_err());
    }

    #[tokio::test]
    async fn local_command_sets_all_tiers_and_keeps_creation_time() {
        let state = fixture().await;
        for tier in ["standard", "pro", "enterprise", "free"] {
            let args = ["set-tier".into(), "sample".into(), tier.into()];
            execute(state.clone(), parse_command(&args).unwrap())
                .await
                .unwrap();
            assert_tier(&state, tier).await;
        }
    }

    #[tokio::test]
    async fn unknown_account_or_tier_leaves_both_records_untouched() {
        let state = fixture().await;
        let before = stored(&state).await;
        let invalid = ["set-tier".into(), "sample".into(), "unknown".into()];
        assert!(parse_command(&invalid).is_err());
        let missing = ["set-tier".into(), "missing".into(), "pro".into()];
        assert_eq!(
            execute(state.clone(), parse_command(&missing).unwrap()).await,
            Err("unknown account")
        );
        let orphan: Option<String> = state.redis.clone().get("tier:missing").await.unwrap();
        assert!(orphan.is_none());
        assert_eq!(stored(&state).await, before);
    }
}

#[cfg(test)]
mod health_behavior {
    use super::*;
    use redis::{Cmd, Pipeline, RedisFuture, Value};

    enum FakeRedis {
        Connected,
        Disconnected,
        Silent,
    }

    impl redis::aio::ConnectionLike for FakeRedis {
        fn req_packed_command<'a>(&'a mut self, cmd: &'a Cmd) -> RedisFuture<'a, Value> {
            assert_eq!(
                cmd.get_packed_command(),
                redis::cmd("PING").get_packed_command()
            );
            Box::pin(async move {
                match self {
                    Self::Connected => Ok(Value::SimpleString("PONG".into())),
                    Self::Disconnected => Err((
                        redis::ErrorKind::IoError,
                        "disconnected from redis://fake:secret@example.invalid",
                    )
                        .into()),
                    Self::Silent => std::future::pending().await,
                }
            })
        }

        fn req_packed_commands<'a>(
            &'a mut self,
            _: &'a Pipeline,
            _: usize,
            _: usize,
        ) -> RedisFuture<'a, Vec<Value>> {
            panic!("unexpected pipeline")
        }

        fn get_db(&self) -> i64 {
            0
        }
    }

    #[tokio::test]
    async fn health_handler_reports_disconnect() {
        use axum::body::{to_bytes, Body};
        use axum::handler::Handler;
        use tokio::io::AsyncWriteExt;

        // Acknowledge the two CLIENT SETINFO commands, then close the queue.
        let (client, mut server) = tokio::io::duplex(4096);
        server.write_all(b"+OK\r\n+OK\r\n").await.unwrap();
        let (redis, driver) =
            redis::aio::MultiplexedConnection::new(&redis::RedisConnectionInfo::default(), client)
                .await
                .unwrap();
        drop(server);
        tokio::spawn(driver);

        let state = AppState {
            redis,
            config: Config {
                redis_url: "redis://fake:secret@example.invalid".into(),
                listen_addr: String::new(),
                service_encryption_key: [0; 32],
                register_secret: None,
                stripe_api_key: None,
                stripe_webhook_secret: None,
                base_url: String::new(),
            },
        };
        let request = http::Request::get("/health").body(Body::empty()).unwrap();
        let response = get(health_check).call(request, state).await;
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        let body = to_bytes(response.into_body(), 1024).await.unwrap();
        assert_eq!(&body[..], b"unavailable");
    }

    #[tokio::test]
    async fn pong_returns_ok() {
        assert_eq!(
            queue_health(&mut FakeRedis::Connected).await,
            (StatusCode::OK, "ok")
        );
    }

    #[tokio::test]
    async fn disconnect_returns_unavailable_without_credentials() {
        assert_eq!(
            queue_health(&mut FakeRedis::Disconnected).await,
            (StatusCode::SERVICE_UNAVAILABLE, "unavailable")
        );
    }

    #[tokio::test]
    async fn silent_queue_returns_unavailable_before_deployment_timeout() {
        let response =
            tokio::time::timeout(Duration::from_secs(5), queue_health(&mut FakeRedis::Silent))
                .await
                .expect("deployment deadline exceeded");
        assert_eq!(response.0, StatusCode::SERVICE_UNAVAILABLE);
    }
}
